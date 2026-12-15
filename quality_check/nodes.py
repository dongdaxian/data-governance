# -*- coding: utf-8 -*-
"""LangGraph 节点定义。

图结构：
  START
    |
  load_excel    -- 读取 Excel，初始化 RowData
    |
  check_rules   -- 规则检查：必填非空 + 中文名 + 类型合法 + 枚举三元一致性 + 域类型匹配 + 数据示例 + 重复
    |
  normalize_enum    -- LLM 规范化枚举值
    |
  check_enum_type_consistency -- 类型与枚举值一致性检查：代码枚举类码值为"是/否"判为应申报标志类；
                                标志类枚举值超过两项判为应申报代码枚举类
    |
  check_semantic    -- LLM 检查业务含义：业务定义非空即送检（不依赖前面的检查结果），输入附枚举值
    |
  combine_results -- 汇总所有检查结果，判定通过/不通过
    |
  soft_check     -- 软性检查：仅对硬性检查通过的行执行字段所属类型/枚举值数量与语义/
                    关键数据项/数据示例提示，不影响检查结果列
    |
  write_excel     -- 输出结果 Excel
          |
  END
"""

from quality_check.state import GraphState, RowData
from quality_check.excel_utils import read_excel, write_excel
from quality_check.llm import (
    get_llm,
    check_business_meaning,
    normalize_enum_values,
    check_field_types,
    check_enum_antonyms,
    check_data_examples,
)
from quality_check.constants import (
    VALID_FIELD_TYPES,
    DOMAIN_WHITELIST,
    KEY_ITEM_RULES,
    ENUM_VALUE_PLACEHOLDERS,
    REQUIRED_FIELDS,
    PLACEHOLDER_BY_FIELD,
    TABLE_NAME_PLACEHOLDERS,
)
from common.domain_rules import (
    parse_domain_type,
    check_data_example,
    is_placeholder_example,
    RE_CHINESE,
)
from common.llm_client import append_module_log, build_row_result_map
from common.llm_batch import raise_if_abort


# ============================================================
# 业务含义检查的送检条件（check_semantic 使用；汇总节点不再复用）
# ============================================================
#
# 送检条件只有一个：业务定义非空。
# 规则 / 类型互斥 / 枚举规范化的结果不参与门控——它们与本检查的判据无关，
# 且把上游失败当作跳过理由，会让申请单必须多轮往返才能拿到语义反馈。
# 「结果没回来」的对账改由 check_semantic_node 记录的送检清单
# （semantic_sent_indices）完成，汇总节点不再重新推导条件。


# ============================================================
# 节点 1: 加载 Excel
# ============================================================

def load_excel_node(state: GraphState) -> dict:
    """读取输入 Excel，初始化 RowData 列表。"""
    print("\n=== 步骤 1/6: 加载 Excel ===")
    rows = read_excel(state["input_file"])
    return {"rows": rows, "semantic_results": [], "enum_results": [], "data_example_results": []}


# ============================================================
# 节点 2: 规则检查
# ============================================================

def _is_invalid_fill(key: str, value: str) -> bool:
    """该字段填写的是否为占位符或无效文本（视同未填写，但单列"信息无效"）。"""
    if key == "data_example":
        return is_placeholder_example(value)
    return value.casefold() in PLACEHOLDER_BY_FIELD.get(key, ())


def _has_table_scope(row: RowData) -> bool:
    """该行是否具备可比对的表归属：表名与字段名都有值，且表名不是占位符。"""
    return bool(
        row["table_name"]
        and row["field_name"]
        and row["table_name"].strip() not in TABLE_NAME_PLACEHOLDERS
    )


def check_rules_node(state: GraphState) -> dict:
    """规则检查：非空 + 中文名含中文字符 + 类型合法 + 枚举三元一致性 + 域类型匹配 + 数据示例 + 重复。

    检查间逻辑依赖：
      必填（含占位符归一） -> 类型合法 -> 枚举三元一致性 / 域类型匹配 -> 数据示例
      重复 在所有行检查完后批量执行，表名为占位符的行不参与

    枚举三元一致性：字段所属类型决定「是否枚举」与「枚举值」的唯一合法形态
      （代码枚举类/标志类：必须为"是"且有枚举值；其余四类：必须为"否"且无枚举值），
      三项合并为一次判断，每行最多产出一条结论。
    """
    print("\n=== 步骤 2/6: 规则检查（非空+中文名+类型+枚举三元+域类型+数据示例+重复）===")
    rows = state["rows"]

    # --- 第一阶段：逐行规则检查 ---

    for row in rows:
        issues = []

        # 必填字段：一次遍历同时判定"为空"与"填写了占位符/无效文本"。
        # 归一化与必填判定合并于此，是因为置空后无法再区分"没填"和"填了无"，
        # 而两者在说明列中的文案不同。
        empty_fields, invalid_fields = [], []
        for key, label in REQUIRED_FIELDS:
            value = str(row[key] or "").strip()
            if not value:
                empty_fields.append(label)
            elif _is_invalid_fill(key, value):
                invalid_fields.append(label)
                row[key] = ""          # 视为未填写，后续检查按空跳过
        if empty_fields:
            issues.append(f"必填字段为空: {', '.join(empty_fields)}")
        if invalid_fields:
            issues.append(f"必填字段信息无效: {', '.join(invalid_fields)}")

        # 枚举值占位符：只置空，不构成不通过（枚举值本身不是必填项）
        if row["enum_values"].strip() in ENUM_VALUE_PLACEHOLDERS:
            row["enum_values"] = ""

        # 字段中文名必须包含至少一个中文字符
        if row["field_name"] and not RE_CHINESE.search(str(row["field_name"]).strip()):
            issues.append(f"字段中文名'{row['field_name']}'必须包含至少一个中文字符")

        # 字段所属类型合法性（类型为空时跳过）
        type_valid = False
        if row["field_type"] and row["field_type"].strip():
            if row["field_type"] not in VALID_FIELD_TYPES:
                issues.append(
                    f"字段所属类型'{row['field_type']}'不合法，"
                    f"必须是{VALID_FIELD_TYPES}中的一种"
                )
            else:
                type_valid = True

        # 枚举三元一致性：字段所属类型 / 是否枚举 / 枚举值 三项联合判定，只报一条结论（依赖类型合法）
        if type_valid and row["is_enum"] and row["is_enum"].strip():
            is_enum_val = row["is_enum"].strip()
            is_enum_required = row["field_type"] in ("代码枚举类", "标志类")
            has_enum_values = bool(row["enum_values"] and row["enum_values"].strip())

            # 期望形态由字段所属类型唯一确定：
            #   代码枚举类/标志类 -> "是否枚举"为"是" 且 有枚举值
            #   其余四类         -> "是否枚举"为"否" 且 无枚举值
            expect_is_enum = "是" if is_enum_required else "否"
            expect_has_values = is_enum_required

            if is_enum_val not in ("是", "否"):
                issues.append(f"'是否枚举'填写为'{is_enum_val}'，必须为'是'或'否'")
            elif is_enum_val != expect_is_enum or has_enum_values != expect_has_values:
                issues.append(
                    f"{row['field_type']}字段的'是否枚举'必须为'{expect_is_enum}'"
                    f"且{'填写' if expect_has_values else '不填写'}枚举值，"
                    f"实际为'{is_enum_val}'且枚举值{'不为空' if has_enum_values else '为空'}"
                )

        # 域类型与字段所属类型匹配（类型不合法或枚举类/标志类直接跳过）
        domain_key = None
        if (
            type_valid
            and row["field_type"] not in ("代码枚举类", "标志类")
            and row["domain_type"]
            and row["domain_type"].strip()
        ):
            domain_key, _ = parse_domain_type(row["domain_type"])
            if domain_key is None:
                issues.append(f"域类型'{row['domain_type']}'格式不合法")
            else:
                whitelist = DOMAIN_WHITELIST.get(row["field_type"], set())
                if domain_key not in whitelist:
                    issues.append(
                        f"域类型'{row['domain_type']}'不允许用于字段所属类型'{row['field_type']}'"
                    )

        # 域类型与数据示例相符（类型不合法或枚举类/标志类直接跳过）
        if (
            type_valid
            and row["field_type"] not in ("代码枚举类", "标志类")
            and domain_key is not None
            and row["data_example"]
            and row["data_example"].strip()
        ):
            ok, reason = check_data_example(
                row["domain_type"], row["data_example"]
            )
            if not ok:
                issues.append(
                    f"数据示例'{row['data_example']}'不符合域类型"
                    f"'{row['domain_type']}'的限制: {reason}"
                )

        row["rule_issues"] = issues
        row["rule_passed"] = len(issues) == 0

    # --- 第二阶段：批量检查重复字段名 ---
    # 表名为占位符时不参与比对：拿"无"当表名去比字段重名没有意义。
    seen = {}  # (table_name, field_name) -> list index in rows
    for list_idx, row in enumerate(rows):
        if not _has_table_scope(row):
            continue
        key = (row["table_name"].strip(), row["field_name"].strip())
        if key in seen:
            dup_msg = f"字段中文名'{row['field_name']}'在表'{row['table_name']}'中重复"
            row["rule_issues"].append(dup_msg)
            row["rule_passed"] = False
            # 同时标记首次出现的行
            first_idx = seen[key]
            first_row = rows[first_idx]
            if dup_msg not in first_row["rule_issues"]:
                first_row["rule_issues"].append(dup_msg)
                first_row["rule_passed"] = False
        else:
            seen[key] = list_idx

    # 统计
    passed = sum(1 for r in rows if r["rule_passed"])
    print(f"  规则检查完成: {passed} 行通过，{len(rows) - passed} 行有问题")
    return {"rows": rows}


# ============================================================
# LLM 业务含义检查（业务定义非空即送检）
# ============================================================

def check_semantic_node(state: GraphState) -> dict:
    """调用 LLM 批量检查业务含义是否有效。

    送检条件只有「业务定义非空」，不依赖规则/类型互斥/枚举规范化的结果；
    输入附枚举值（规范化结果优先，回退原始输入）辅助模型理解字段语义；
    中文表名仅在 LLM 输入层拼接到业务含义前（表名为占位符时不拼接），
    不修改原始数据和输出 Excel。
    送检行号写入 semantic_sent_indices，供汇总节点对账（区分「没送」与「送了没回」）。
    """
    print("\n=== 步骤 5/6: LLM 业务含义检查 ===")
    if state.get("abort_reason"):
        print(f"  [跳过] 本轮已熔断，不再调用模型：{state['abort_reason']}")
        return {"semantic_results": [], "semantic_sent_indices": []}
    rows = state["rows"]
    enum_map, _ = build_row_result_map(state.get("enum_results", []))

    rows_to_check = []
    for r in rows:
        if not r["business_meaning"]:
            continue
        er = enum_map.get(r["index"])
        enum_value = ""
        if er and er.get("normalized"):
            enum_value = er["normalized"]
        elif r["enum_values"]:
            enum_value = r["enum_values"]
        table_name = r["table_name"].strip()
        # 表名为占位符时不拼接：它不构成有效业务上下文，拼接反而干扰语义判断。
        business_meaning_for_llm = (
            f"来自表“{table_name}”。{r['business_meaning']}"
            if table_name and table_name not in TABLE_NAME_PLACEHOLDERS
            else r["business_meaning"]
        )
        rows_to_check.append({
            "row_index": r["index"],
            "中文字段名": r["field_name"],
            "业务含义": business_meaning_for_llm,
            "枚举值": enum_value,
        })

    sent_indices = [r["row_index"] for r in rows_to_check]

    if not rows_to_check:
        print("  没有需要检查的行（业务定义全部为空）")
        return {"semantic_results": [], "semantic_sent_indices": []}

    print(f"  共 {len(rows_to_check)} 行需要检查业务含义")
    abort: dict = {}
    try:
        llm = get_llm()
        results = check_business_meaning(llm, rows_to_check, abort=abort)
        for item in results:
            append_module_log(
                "quality_check",
                f"  行 {item['row_index']} 业务定义判定: "
                f"{'有效' if item['is_meaningful'] else '无效'} | "
                f"推理: {item['reasoning']}\n",
            )
        if abort:
            print(f"  [ERROR] 业务含义检查熔断：{abort['reason']}")
            print(f"  已完成 {len(results)} 行，其余行在汇总阶段判不通过（LLM 中断，请重跑）")
            return {
                "semantic_results": results,
                "semantic_sent_indices": sent_indices,
                "abort_reason": abort["reason"],
            }
        print(f"  业务含义检查完成，共 {len(results)} 条结果")
        return {"semantic_results": results, "semantic_sent_indices": sent_indices}
    except Exception as e:
        raise_if_abort(e)   # 未被降级捕获的熔断异常仍需上抛
        print(f"  [WARNING] LLM 业务含义检查失败: {e}")
        print("  跳过语义检查，其余检查结果照常输出（相关行按未返回提示）")
        # 已送检但整体失败：仍记录送检清单，汇总时按「未返回」提示而非静默通过
        return {"semantic_results": [], "semantic_sent_indices": sent_indices}


# ============================================================
# LLM 枚举值规范化（check_rules 之后执行）
# ============================================================

def normalize_enum_node(state: GraphState) -> dict:
    """调用 LLM 批量规范化枚举值。

    仅跳过枚举值为空的行，与规则检查结果互不影响。
    """
    print("\n=== 步骤 3a/6: LLM 枚举值规范化 ===")
    if state.get("abort_reason"):
        print(f"  [跳过] 本轮已熔断，不再调用模型：{state['abort_reason']}")
        return {"enum_results": []}
    rows = state["rows"]

    rows_with_enum = [
        {
            "row_index": r["index"],
            "枚举值": r["enum_values"],
        }
        for r in rows
        if r["enum_values"]
    ]

    if not rows_with_enum:
        print("  没有需要规范化的枚举值")
        return {"enum_results": []}

    print(f"  共 {len(rows_with_enum)} 行有枚举值需要处理")
    abort: dict = {}
    try:
        llm = get_llm()
        results = normalize_enum_values(llm, rows_with_enum, abort=abort)
        if abort:
            print(f"  [ERROR] 枚举值规范化熔断：{abort['reason']}")
            print(f"  已完成 {len(results)} 行，其余行在汇总阶段判不通过（LLM 中断，请重跑）")
            return {"enum_results": results, "abort_reason": abort["reason"]}
        print(f"  枚举值规范化完成，共 {len(results)} 条结果")
        return {"enum_results": results}
    except Exception as e:
        raise_if_abort(e)   # 未被降级捕获的熔断异常仍需上抛
        print(f"  [WARNING] LLM 枚举值规范化失败: {e}")
        print("  跳过枚举值规范化，仅输出规则检查结果")
        return {"enum_results": []}


# ============================================================
# 字段类型与枚举值一致性检查
# ============================================================

def check_enum_type_consistency_node(state: GraphState) -> dict:
    """检查字段所属类型与枚举值数量/码值是否一致。

    使用规范化后的枚举值做两类硬性检查：
      - 代码枚举类：码值有且仅有"是"和"否"时，应为标志类；
      - 标志类：枚举值超过两项时，应为代码枚举类。
    """
    print("\n=== 步骤 4/7: 类型与枚举值一致性检查 ===")
    rows = state["rows"]
    enum_map, duplicate_enum_indices = build_row_result_map(
        state.get("enum_results", [])
    )

    flagged = 0
    for row in rows:
        row["flag_issues"] = []

        # 枚举值规范化结果重复时不做互斥判断，交由汇总节点统一标记人工复核
        if row["index"] in duplicate_enum_indices:
            continue

        if row["field_type"] not in ("代码枚举类", "标志类") or not row["enum_values"]:
            continue

        er = enum_map.get(row["index"])
        # 枚举值缺代码的行已在汇总阶段判不通过，跳过标志类误用检查
        if er is not None and not er["has_codes"]:
            continue

        # 优先使用规范化后的枚举值，规范化结果缺失（含未触发规范化）时回退原始枚举值
        normalized = er["normalized"] if (er and er["normalized"]) else row["enum_values"]
        if not normalized:
            continue

        # 去掉代码，只看码值
        code_values = set()
        for item in normalized.split(";"):
            item = item.strip()
            if not item:
                continue
            if "-" in item:
                code_values.add(item.partition("-")[2].strip())
            else:
                code_values.add(item)

        item_count = _enum_item_count(normalized)
        if row["field_type"] == "代码枚举类" and code_values == {"是", "否"}:
            row["flag_issues"].append(
                "代码枚举类字段的枚举值有且仅有'是'和'否'，应申报为标志类"
            )
            flagged += 1
        elif row["field_type"] == "标志类" and item_count > 2:
            row["flag_issues"].append(
                f"标志类字段的枚举值超过两项（实际{item_count}项），应申报为代码枚举类"
            )
            flagged += 1

    print(f"  发现 {flagged} 行字段类型与枚举值可能不一致")
    return {"rows": rows}


# ============================================================
# 节点 5: 汇总检查结果
# ============================================================

def _abort_route(reason: str) -> str:
    """从熔断信息里取出发生熔断的检查名（形如 "[业务含义检查] ..."）。"""
    start = reason.find("[")
    end = reason.find("]", start + 1)
    return reason[start + 1:end] if start >= 0 and end > start else ""


def _missing_llm_evidence(row: RowData, idx: int, semantic_map: dict, enum_map: dict) -> bool:
    """该行是否缺少必需的 LLM 结论（有业务定义要语义检查、有枚举值要规范化）。"""
    if row["business_meaning"] and idx not in semantic_map:
        return True
    if row["enum_values"] and idx not in enum_map:
        return True
    return False


def combine_results_node(state: GraphState) -> dict:
    """汇总规则检查、业务含义检查、类型一致性检查、枚举规范化的结果，判定通过/不通过。

    业务含义检查的结果按「送检清单」对账：清单内有结果则采信；清单内无结果视为模型漏返回；
    不在清单内（业务定义为空）不提示。模型重复返回/漏返回属过程性提醒，仅在该行
    没有其他失败原因时写入说明。
    """
    print("\n=== 步骤 6/7: 汇总检查结果 ===")
    rows = state["rows"]
    abort_reason = state.get("abort_reason", "")

    semantic_map, duplicate_semantic_indices = build_row_result_map(
        state.get("semantic_results", [])
    )
    enum_map, duplicate_enum_indices = build_row_result_map(
        state.get("enum_results", [])
    )
    sent_indices = set(state.get("semantic_sent_indices", []))

    for row in rows:
        idx = row["index"]
        reasons = []
        # 过程性提醒（模型重复返回/漏返回）：先收集，只有该行没有任何其他失败原因时才补记，
        # 避免模型整体异常时全表刷屏、掩盖真正的格式问题
        pending_notes = []

        # 规则检查问题
        if row["rule_issues"]:
            reasons.extend(row["rule_issues"])

        # 类型与枚举值一致性问题
        if row["flag_issues"]:
            reasons.extend(row["flag_issues"])

        # 业务含义检查结果（说明列写结论前缀 + 完整推理）
        if idx in duplicate_semantic_indices:
            pending_notes.append("LLM返回重复结果，业务含义检查需人工复核")
        elif idx in semantic_map:
            sr = semantic_map[idx]
            row["is_meaningful"] = sr["is_meaningful"]
            row["meaning_reason"] = sr["reasoning"]
            if not sr["is_meaningful"]:
                reasons.append(f"业务定义不清晰。{row['meaning_reason']}")
        elif idx in sent_indices:
            # 已送检但 LLM 未返回该行结果
            row["is_meaningful"] = True
            row["meaning_reason"] = ""
            pending_notes.append("LLM未返回该行结果，业务含义检查需人工复核")
        else:
            # 业务定义为空，未送检
            row["is_meaningful"] = True
            row["meaning_reason"] = ""

        # LLM 熔断：该行缺少必需的 LLM 依据时判不通过，说明写明是系统中断而非数据问题。
        # 结果列只有"通过/不通过"两种取值，"没算完"由说明和进程退出码区分。
        # 放在"缺结果"提示之前，否则会被当成过程性异常记成普通不通过原因。
        if not reasons and abort_reason and _missing_llm_evidence(
            row, idx, semantic_map, enum_map
        ):
            route = _abort_route(abort_reason)
            row["check_result"] = "不通过"
            row["fail_reason"] = (
                f"LLM 中断（{route}），本行未完成检查（非数据问题），请重跑"
            )
            continue

        # 枚举值规范化结果
        if idx in duplicate_enum_indices:
            reasons.append("LLM返回重复结果，枚举值规范化需人工复核")
        elif idx in enum_map:
            er = enum_map[idx]
            if not er["has_codes"]:
                reasons.append("枚举值缺少代码，应填写'代码-码值'形式")
                row["normalized_enum"] = ""   # 保留原始枚举值输出
            else:
                row["normalized_enum"] = er["normalized"]
        elif row["enum_values"]:
            reasons.append("LLM未返回该行枚举值规范化结果，需人工复核")

        # 过程性提醒仅在该行没有其他失败原因时补记
        if not reasons:
            reasons.extend(pending_notes)

        # 判定最终结果
        if reasons:
            row["check_result"] = "不通过"
            row["fail_reason"] = "\n".join(f"{i}. {r}" for i, r in enumerate(reasons, 1))
        else:
            row["check_result"] = "通过"
            row["fail_reason"] = ""

    passed = sum(1 for r in rows if r["check_result"] == "通过")
    failed = len(rows) - passed
    print(f"  检查结果: 通过 {passed} 行，不通过 {failed} 行")
    return {"rows": rows}


# ============================================================
# 软性检查（字段所属类型 + 枚举值数量/语义提示，汇总后执行）
# ============================================================

def soft_check_node(state: GraphState) -> dict:
    """执行软性检查，并将结果统一写入辅助提示列。

    仅检查硬性检查通过的记录：
      - 字段所属类型检查：非代码枚举类/标志类的通用语义类型提示；
      - 枚举值数量/语义提示：代码枚举类或标志类枚举值两项时由 LLM 判断；
      - 数据示例语义提示：LLM 判断示例有效性、示例和名称、含义、类型是否匹配。
    结果写入"辅助提示"列，不影响"检查结果"列判定。
    """
    print("\n=== 软性检查（字段所属类型 + 枚举值 + 数据示例）===")
    if state.get("abort_reason"):
        print(f"  [跳过] 本轮已熔断，不再调用模型：{state['abort_reason']}")
        return {}
    rows = state["rows"]
    rows = [r for r in rows if r["check_result"] == "通过"]

    rows_to_check = [
        {
            "row_index": r["index"],
            "中文字段名": r["field_name"],
            "业务定义": r["business_meaning"],
            "字段所属类型": r["field_type"],
            "数据示例": r["data_example"],
        }
        for r in rows
        if r["field_type"] not in ("代码枚举类", "标志类")
    ]

    antonym_rows = []
    for r in rows:
        if r["field_type"] not in ("代码枚举类", "标志类"):
            continue
        enum_str = r["normalized_enum"] or r["enum_values"]
        if _enum_item_count(enum_str) != 2:
            continue
        values = _extract_code_values(enum_str)
        if len(values) < 2:
            continue
        antonym_rows.append({
            "row_index": r["index"],
            "中文字段名": r["field_name"],
            "词语1": values[0],
            "词语2": values[1],
        })

    example_rows = [
        {
            "row_index": r["index"],
            "中文字段名": r["field_name"],
            "业务定义": r["business_meaning"],
            "字段所属类型": r["field_type"],
            "数据示例": r["data_example"],
        }
        for r in rows
        if r["field_type"] not in ("代码枚举类", "标志类")
    ]

    print(
        f"  共 {len(rows_to_check)} 行需要检查字段所属类型，"
        f"{len(antonym_rows)} 行需要检查枚举值反义词，"
        f"{len(example_rows)} 行需要检查数据示例语义"
    )
    type_sent_indices = {r["row_index"] for r in rows_to_check}
    antonym_sent_indices = {r["row_index"] for r in antonym_rows}
    example_sent_indices = {r["row_index"] for r in example_rows}

    abort: dict = {}

    type_results: list[dict] = []
    type_result_map: dict[int, dict] = {}
    duplicate_type_indices: set[int] = set()
    type_error = ""
    if rows_to_check and not abort:
        try:
            type_results = check_field_types(get_llm(), rows_to_check, abort=abort)
            type_result_map, duplicate_type_indices = build_row_result_map(type_results)
        except Exception as exc:
            raise_if_abort(exc)
            type_error = str(exc)

    antonym_results: list[dict] = []
    antonym_result_map: dict[int, dict] = {}
    duplicate_antonym_indices: set[int] = set()
    antonym_error = ""
    if antonym_rows and not abort:
        try:
            antonym_results = check_enum_antonyms(get_llm(), antonym_rows, abort=abort)
            antonym_result_map, duplicate_antonym_indices = build_row_result_map(
                antonym_results
            )
        except Exception as exc:
            raise_if_abort(exc)
            antonym_error = str(exc)

    example_results: list[dict] = []
    example_result_map: dict[int, dict] = {}
    duplicate_example_indices: set[int] = set()
    example_error = ""
    if example_rows and not abort:
        try:
            example_results = check_data_examples(get_llm(), example_rows, abort=abort)
            example_result_map, duplicate_example_indices = build_row_result_map(
                example_results
            )
        except Exception as exc:
            raise_if_abort(exc)
            example_error = str(exc)

    for row in rows:
        notes = list(_get_key_item_notes(row))
        r = type_result_map.get(row["index"])
        if type_error and row["index"] in type_sent_indices:
            notes.append("LLM字段所属类型检查未执行，需人工复核")
        elif row["index"] in duplicate_type_indices:
            notes.append("LLM返回重复结果，字段所属类型检查需人工复核")
        elif r is None and row["index"] in type_sent_indices:
            notes.append("LLM未返回该行结果，字段所属类型检查需人工复核")
        elif r is not None and not r["is_correct"]:
            notes.append(
                f"因为{r['reasoning']}，当前字段所属类型可能错误，"
                f"应为{r['correct_type']}，请联系业务确认"
            )

        enum_vals = row["normalized_enum"] or row["enum_values"]
        if enum_vals and _enum_item_count(enum_vals) == 1:
            if row["field_type"] == "标志类":
                notes.append(
                    f"标志类应有两项语义相反的取值，当前仅有'{enum_vals}'，请人工确认"
                )
            else:
                notes.append(
                    f"枚举值仅有一个取值'{enum_vals}'，"
                    f"请确认该字段是否为枚举类型或需补充其他枚举值"
                )
        notes.extend(_get_enum_duplicate_notes(enum_vals))

        ar = antonym_result_map.get(row["index"])
        if antonym_error and row["index"] in antonym_sent_indices:
            notes.append("LLM枚举值反义词检查未执行，需人工复核")
        elif row["index"] in duplicate_antonym_indices:
            notes.append("LLM返回重复结果，枚举值反义词检查需人工复核")
        elif ar is None and row["index"] in antonym_sent_indices:
            notes.append("LLM未返回该行结果，枚举值反义词检查需人工复核")
        elif ar is not None and row["field_type"] == "代码枚举类" and ar["is_antonym"]:
            notes.append(
                f"枚举值两项（{enum_vals}）为反义词，"
                f"该字段可能应为标志类而非代码枚举类，请联系业务确认"
            )
        elif ar is not None and row["field_type"] == "标志类" and not ar["is_antonym"]:
            notes.append(
                f"枚举值两项（{enum_vals}）不能理解为反义词或'是/否'关系，"
                f"该字段可能不是标志类，请联系业务确认"
            )

        er = example_result_map.get(row["index"])
        if example_error and row["index"] in example_sent_indices:
            notes.append("LLM数据示例语义检查未执行，需人工复核")
        elif row["index"] in duplicate_example_indices:
            notes.append("LLM返回重复结果，数据示例语义检查需人工复核")
        elif er is None and row["index"] in example_sent_indices:
            notes.append("LLM未返回该行结果，数据示例语义检查需人工复核")
        elif er is not None and not er["is_valid"]:
            notes.append(f"数据示例存在问题：{er['reasoning']}")
        unique_notes = list(dict.fromkeys(notes))
        row["soft_check_result"] = "\n".join(
            f"{i}. {n}" for i, n in enumerate(unique_notes, 1)
        )

    if type_error or antonym_error or example_error:
        print(
            f"  [WARNING] LLM软性检查部分失败: "
            f"字段类型={type_error or '正常'}, "
            f"枚举反义词={antonym_error or '正常'}, "
            f"数据示例={example_error or '正常'}"
        )
    print(
        f"  软性检查完成：字段所属类型 {len(type_results)} 条结果，"
        f"枚举值反义词 {len(antonym_results)} 条结果，"
        f"数据示例语义 {len(example_results)} 条结果"
    )
    result = {
        "soft_check_results": type_results,
        "data_example_results": example_results,
    }
    if abort:
        print(f"  [ERROR] 软性检查熔断：{abort['reason']}（检查结果不受影响，辅助提示可能不全）")
        result["abort_reason"] = abort["reason"]
    return result

def _enum_item_count(enum_values) -> int:
    """统计枚举值拆分的项数（规范化格式以分号分隔）。"""
    if not enum_values:
        return 0
    return len([p for p in str(enum_values).split(";") if p.strip()])


def _extract_code_values(enum_values) -> list[str]:
    """将枚举值拆分为码值列表（"代码-码值;代码-码值" -> ["码值1", "码值2"]）。

    按分号拆分，每项含"-"时取第一个"-"之后的部分作为码值，否则整项即为码值。
    """
    values = []
    for item in str(enum_values).split(";"):
        item = item.strip()
        if not item:
            continue
        if "-" in item:
            values.append(item.partition("-")[2].strip())
        else:
            values.append(item)
    return values


def _get_key_item_notes(row: RowData) -> list[str]:
    """按字段名后缀和首个数据示例长度检查关键数据项口径。"""
    field_name = row["field_name"].strip()
    rule = next(
        (item for item in KEY_ITEM_RULES if field_name.endswith(item["keywords"])),
        None,
    )
    if not rule:
        return []

    first_example = str(row["data_example"] or "").strip()
    for separator in ("；", ";", "，", ",", "、"):
        first_example = first_example.split(separator, 1)[0].strip()
    if not first_example:
        return []

    example_length = len(first_example)
    if example_length in rule["allowed_lengths"]:
        return []
    return [
        f"{rule['category']}类字段数据示例长度为{example_length}位，"
        f"{rule['message']}"
    ]


def _get_enum_duplicate_notes(enum_values: str) -> list[str]:
    """检查规范化枚举值中的重复码和重复码值。"""
    enum_items = [
        item.strip()
        for item in str(enum_values).split(";")
        if item.strip()
    ]
    if len(enum_items) <= 1:
        return []

    code_parts = [
        item.partition("-")[0].strip() if "-" in item else ""
        for item in enum_items
    ]
    value_parts = [
        item.partition("-")[2].strip() if "-" in item else item
        for item in enum_items
    ]
    duplicate_codes = [
        code for code in set(code_parts) if code and code_parts.count(code) > 1
    ]
    duplicate_values = [
        value for value in set(value_parts) if value and value_parts.count(value) > 1
    ]
    notes = []
    if duplicate_codes:
        notes.append(f"枚举码重复：{'、'.join(duplicate_codes)}出现多次，请人工确认")
    if duplicate_values:
        notes.append(f"枚举码值重复：{'、'.join(duplicate_values)}出现多次，请人工确认")
    return notes


# ============================================================
# 节点 6: 写入 Excel
# ============================================================

def write_excel_node(state: GraphState) -> dict:
    """将检查结果写入输出 Excel。"""
    print("\n=== 步骤 7/7: 写入结果 Excel ===")
    write_excel(state["output_file"], state["rows"], state["input_file"])
    return {}
