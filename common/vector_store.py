# -*- coding: utf-8 -*-

"""向量存储与检索模块 -- 基于 Milvus + bge-large-zh-v1.5 的稠密/稀疏混合检索。



核心功能：

  1. bge-large-zh-v1.5 文本向量化（CPU 推理，单例懒加载）

  2. Milvus 集合管理（创建 / 删除 / 加载）

  3. 数据写入（标准编号 + 中文名 + 业务定义 -> 4 路向量）

  4. 混合检索（稠密 top_k + 稀疏 top_k -> 合并去重）



环境说明：

  - VPN/梯子场景：gRPC（Milvus）走 HTTP 代理隧道，HF 下载绕过代理直连镜像

  - 代理连接不稳定时自动重试（最多 5 次，指数退避）

  - NumPy 2.x：numexpr/bottleneck/h5py 兼容性已处理

  - 模型下载：使用 hf-mirror.com 国内镜像；已缓存后自动离线加载

"""

import os

import sys

import time

import logging

import functools


# ============================================================

# 环境预处理（必须在 import pymilvus / transformers 之前执行）

# ============================================================


# 1. NumPy 2.x 兼容

sys.modules.setdefault("numexpr", None)

sys.modules.setdefault("bottleneck", None)


# 2. TRANSFORMERS_NO_TF / USE_TF 已移至 config.py（确保在 langchain 导入链之前生效）


from config import (
    MILVUS_URI,
    MILVUS_TOKEN,
    MILVUS_LITE_DB,
    MILVUS_COLLECTION,
    TYPE_COLLECTION_MAP,
    MILVUS_PROXY,
    EMBED_MODEL_NAME,
    EMBED_DIMENSION,
    EMBED_QUERY_INSTRUCTION,
    EMBED_DEVICE,
    DENSE_NAME_WEIGHT,
)


# 3. 代理配置：必须在设置 NO_PROXY 之前执行


def _setup_proxy():

    if MILVUS_PROXY == "none":
        return

    if MILVUS_PROXY and MILVUS_PROXY != "auto":
        os.environ["HTTP_PROXY"] = MILVUS_PROXY

        os.environ["HTTPS_PROXY"] = MILVUS_PROXY

        return

    import urllib.request

    proxies = urllib.request.getproxies()

    http_proxy = proxies.get("http") or proxies.get("https")

    if http_proxy:
        os.environ["HTTP_PROXY"] = http_proxy

        os.environ["HTTPS_PROXY"] = http_proxy

        _logger.info("检测到系统代理: %s", http_proxy)


_logger = logging.getLogger(__name__)

_setup_proxy()


# 4. NO_PROXY：HF 域名绕过代理直连镜像（在 _setup_proxy 之后设置）

_hf_domains = (
    "hf-mirror.com,huggingface.co,cdn-lfs.huggingface.co,"
    "cdn-lfs-us-1.huggingface.co,cdn-lfs-eu-1.huggingface.co"
)

_existing = os.environ.get("NO_PROXY", "")

os.environ["NO_PROXY"] = _existing + "," + _hf_domains if _existing else _hf_domains


from pymilvus import MilvusClient, DataType, Function, FunctionType, MilvusException

from common.exceptions import (
    GovernanceError,
    NonRetryableError,
    MilvusAuthError,
    MilvusConnectionError,
    MilvusSchemaError,
)


# ============================================================

# 重试装饰器（VPN 代理连接不稳定时自动重试）

# ============================================================


MAX_RETRIES = 5

RETRY_BASE_DELAY = 3  # 秒


def translate_milvus_error(e: Exception) -> GovernanceError:
    """将 Milvus 原始异常翻译为分类异常，供重试与上层熔断判断。

    未识别的异常保守当作可重试的连接类错误（保持原有重试行为）。
    """
    if isinstance(e, GovernanceError):
        return e

    msg = str(e).lower()

    if isinstance(e, MilvusException):
        if any(k in msg for k in ("unauthenticated", "invalid credential", "permission", "authentication")):
            return MilvusAuthError(f"Milvus 鉴权失败，请检查 MILVUS_TOKEN: {e}")
        if any(k in msg for k in ("collection not found", "field not found", "dimension", "schema")):
            return MilvusSchemaError(f"Milvus schema 不匹配: {e}")

    return MilvusConnectionError(f"Milvus 连接/网络错误: {type(e).__name__}: {e}")


def with_retry(func):
    """带指数退避的重试装饰器；不可重试错误（鉴权/配置/schema）立刻抛出不重试。"""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):

        last_error = None

        for attempt in range(MAX_RETRIES):
            try:
                return func(*args, **kwargs)

            except Exception as e:
                translated = translate_milvus_error(e)

                if isinstance(translated, NonRetryableError):
                    raise translated from e

                last_error = translated

                if attempt < MAX_RETRIES - 1:
                    delay = RETRY_BASE_DELAY * (2**attempt)

                    _logger.warning(
                        "操作失败 (尝试 %d/%d): %s，%ds 后重试...",
                        attempt + 1,
                        MAX_RETRIES,
                        type(translated).__name__,
                        delay,
                    )

                    time.sleep(delay)

                else:
                    _logger.error("操作失败，已达最大重试次数 %d", MAX_RETRIES)

        raise last_error

    return wrapper


# ============================================================

# 向量模型

# ============================================================


_embedder = None


def get_embedder():
    """懒加载 bge-large-zh-v1.5 模型（单例，CPU 推理）。"""

    global _embedder

    if _embedder is None:
        from sentence_transformers import SentenceTransformer

        _logger.info("加载向量模型: %s", EMBED_MODEL_NAME)

        _embedder = SentenceTransformer(EMBED_MODEL_NAME, device=EMBED_DEVICE)

        _logger.info(
            "模型加载完成，维度: %d",
            _embedder.get_sentence_embedding_dimension(),
        )

    return _embedder


def embed_texts(texts, is_query=False):
    """将文本列表转为稠密向量（1024 维）。


    Args:

        texts: 待向量化的文本列表

        is_query: True 时添加 BGE 检索指令前缀

    """

    model = get_embedder()

    if is_query:
        texts = [EMBED_QUERY_INSTRUCTION + t for t in texts]

    embeddings = model.encode(
        texts,
        normalize_embeddings=True,
        show_progress_bar=len(texts) > 100,
        batch_size=32,
    )

    return embeddings.tolist()


# ============================================================

# Milvus 集合管理

# ============================================================


_client = None
_loaded_collections = set()


@with_retry
def get_client():
    """获取 Milvus 客户端（单例，带重试）。"""

    global _client

    if _client is not None:
        # 验证连接是否还活着

        try:
            _client.list_collections()

            return _client

        except Exception:
            _client = None

    if MILVUS_LITE_DB:
        # milvus-lite 本地模式：无鉴权，不能传 token，否则报鉴权错误
        _client = MilvusClient(uri=MILVUS_LITE_DB)
    else:
        _client = MilvusClient(uri=MILVUS_URI, token=MILVUS_TOKEN, timeout=30)

    _logger.info("Milvus 连接成功: %s", _client.get_server_version())

    return _client


@with_retry
def create_collection(client, collection_name=None):
    """创建非代码枚举类字典向量集合（含 4 路向量 + 2 个 BM25 函数）。"""

    collection_name = collection_name or MILVUS_COLLECTION

    if client.has_collection(collection_name):
        _logger.info("集合 %s 已存在，跳过创建", collection_name)

        return

    schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False)

    # 中文分词器：milvus-lite 仅支持 "jieba"，远程 Milvus 2.5+ 用 "chinese"（内部即 jieba）
    analyzer_type = "jieba" if MILVUS_LITE_DB else "chinese"

    schema.add_field("standard_id", DataType.VARCHAR, is_primary=True, max_length=20)

    schema.add_field(
        "name_text",
        DataType.VARCHAR,
        max_length=200,
        enable_analyzer=True,
        analyzer_params={"type": analyzer_type},
    )

    schema.add_field("name_dense", DataType.FLOAT_VECTOR, dim=EMBED_DIMENSION)

    schema.add_field("name_sparse", DataType.SPARSE_FLOAT_VECTOR, max_length=1000)

    schema.add_field(
        "meaning_text",
        DataType.VARCHAR,
        max_length=4000,
        enable_analyzer=True,
        analyzer_params={"type": analyzer_type},
    )

    schema.add_field("meaning_dense", DataType.FLOAT_VECTOR, dim=EMBED_DIMENSION)

    schema.add_field("meaning_sparse", DataType.SPARSE_FLOAT_VECTOR, max_length=1000)

    schema.add_function(
        Function(
            name="name_bm25",
            function_type=FunctionType.BM25,
            input_field_names=["name_text"],
            output_field_names=["name_sparse"],
        )
    )

    schema.add_function(
        Function(
            name="meaning_bm25",
            function_type=FunctionType.BM25,
            input_field_names=["meaning_text"],
            output_field_names=["meaning_sparse"],
        )
    )

    index_params = client.prepare_index_params()

    index_params.add_index(
        field_name="name_dense",
        index_type="HNSW",
        metric_type="COSINE",
        params={"M": 16, "efConstruction": 200},
    )

    index_params.add_index(
        field_name="meaning_dense",
        index_type="HNSW",
        metric_type="COSINE",
        params={"M": 16, "efConstruction": 200},
    )

    index_params.add_index(
        field_name="name_sparse",
        index_type="SPARSE_INVERTED_INDEX",
        metric_type="BM25",
    )

    index_params.add_index(
        field_name="meaning_sparse",
        index_type="SPARSE_INVERTED_INDEX",
        metric_type="BM25",
    )

    # 先建集合：不传 index_params，避免 MilvusClient 自动 load 时使用默认副本数(2)，
    # 导致单节点部署报 service resource insufficient；加载由 ensure_loaded 按副本数 1 完成
    client.create_collection(
        collection_name=collection_name,
        schema=schema,
        index_params=None,
    )
    client.create_index(collection_name=collection_name, index_params=index_params)
    _logger.info("集合 %s 创建成功", collection_name)


def drop_collection(client, collection_name=None):
    """删除集合。"""

    collection_name = collection_name or MILVUS_COLLECTION

    if client.has_collection(collection_name):
        client.drop_collection(collection_name)

        _logger.info("集合 %s 已删除", collection_name)


@with_retry
def ensure_loaded(client, collection_name=None):
    """确保集合已加载到内存（检索前必须加载）。

    使用模块级集合缓存已加载的 collection，避免重复调用 load_collection。
    """

    collection_name = collection_name or MILVUS_COLLECTION

    if collection_name in _loaded_collections:
        return

    # 显式按 1 副本加载：单节点部署只有 1 个 streaming node，
    # 服务端默认副本数 > 1 时会报 service resource insufficient；
    # milvus-lite 本地模式不支持 replica_number 参数，仅远程服务端传入
    if MILVUS_LITE_DB:
        client.load_collection(collection_name)
    else:
        client.load_collection(collection_name, replica_number=1)
    _loaded_collections.add(collection_name)


# ============================================================

# 数据写入

# ============================================================


def insert_standards(client, records, collection_name=None, batch_size=500):
    """批量写入字典标准到 Milvus（带重试）。

    要求 records 已含全部字段（含向量）；向量全量驻留内存，
    仅适用于小规模数据或自检脚本，全量建库请使用 insert_with_embeddings。
    """

    collection_name = collection_name or MILVUS_COLLECTION

    total = len(records)

    for i in range(0, total, batch_size):
        batch = records[i : i + batch_size]

        @with_retry
        def _upsert():

            client.upsert(collection_name=collection_name, data=batch)

        _upsert()

        done = min(i + batch_size, total)

        _logger.info("写入进度: %d/%d", done, total)

    _logger.info("写入完成，共 %d 条", total)


# 建库分批流水线默认批大小：向量按批驻留（embed -> 组装 -> 写入 -> 释放），
# 峰值内存与全量条数无关；数万条规模的全量建库必须走此路径，禁止全量一把梭
BUILD_INSERT_BATCH = 800


def insert_with_embeddings(
    client,
    records,
    collection_name=None,
    embed_fields=None,
    batch_size=None,
    write=True,
    write_mode="upsert",
    dedupe=False,
    flush=True,
):
    """分批流水线建库：逐批「向量化 -> 组装 -> 写入 -> 释放」。

    与「全量 embed 后整批写入」产出完全一致（同 schema、同模型、同清洗数据），
    仅把向量驻留窗口从全量缩小到单批，内存峰值 O(batch) 与总条数无关。

    批内通过浅拷贝 {**r} 组装写入结构，向量写进批内副本而非 records 本身，
    保证 records 全程只驻留标量字段。

    Args:
        client: Milvus 客户端
        records: 待写入记录（list[dict]，须含 embed_fields 中的全部文本字段）
        collection_name: 目标集合
        embed_fields: [(文本字段, 向量字段), ...] 向量化路由，如标准库
            [("name_text", "name_dense"), ("meaning_text", "meaning_dense")]、
            码值库 [("value_text", "value_dense")]
        batch_size: 分批大小，默认 BUILD_INSERT_BATCH
        write: False 时仅向量化不写入（--dry-run 验证模型链路用）
        write_mode: "upsert"（记录自带主键，幂等覆盖，标准库）或
            "insert"（auto_id 主键，码值库）
        dedupe: True 时批内按文本去重后再向量化（码值文本全局重复率高，
            仅支持单路 embed_fields）
        flush: 写入完成后是否 flush 落盘。milvus-lite 本地模式下集合元数据与
            数据只在 flush 时持久化，进程退出前不 flush 会整体丢失；远程
            Milvus 由服务端自动持久化，无此要求

    Returns:
        实际处理的记录总数
    """
    if not embed_fields:
        raise ValueError("insert_with_embeddings 需要 embed_fields 声明向量化路由")
    if dedupe and len(embed_fields) != 1:
        raise ValueError("dedupe 批内去重仅支持单路 embed_fields")

    collection_name = collection_name or MILVUS_COLLECTION
    batch_size = batch_size or BUILD_INSERT_BATCH
    total = len(records)
    done_count = 0

    for i in range(0, total, batch_size):
        batch = records[i : i + batch_size]
        t0 = time.time()

        data = [{**r} for r in batch]
        for text_field, vec_field in embed_fields:
            texts = [r[text_field] for r in batch]
            if dedupe:
                uniq_texts = list(dict.fromkeys(texts))
                uniq_vecs = embed_texts(uniq_texts, is_query=False)
                vec_map = dict(zip(uniq_texts, uniq_vecs))
                vecs = [vec_map[t] for t in texts]
                del uniq_texts, uniq_vecs, vec_map
            else:
                vecs = embed_texts(texts, is_query=False)
            for d, v in zip(data, vecs):
                d[vec_field] = v
            del texts, vecs

        if write:
            if write_mode == "upsert":

                @with_retry
                def _write():
                    client.upsert(collection_name=collection_name, data=data)

            elif write_mode == "insert":

                @with_retry
                def _write():
                    client.insert(collection_name=collection_name, data=data)

            else:
                raise ValueError(f"不支持的 write_mode: {write_mode}")
            _write()

        done_count += len(data)
        print(
            f"  流水线进度: {done_count}/{total}（本批 {len(data)} 条，"
            f"向量化 {time.time() - t0:.1f}s）"
        )

        del batch, data

    # milvus-lite 本地模式：不 flush 则集合元数据与数据不会落盘（进程退出即丢失）
    if write and flush:
        client.flush(collection_name)

    return done_count


# ============================================================

# 检索

# ============================================================


@with_retry
def search(query_name, query_meaning, top_k=10, field_type=None, collection_name=None, client=None):
    """混合检索：稠密 top_k + 稀疏(名称/含义) top_k -> 三路并集去重。

    检索流程：
      1. 稠密检索：name_dense + meaning_dense 各取 top_k*5，
         按 DENSE_NAME_WEIGHT 权重合并得分，取 top_k（语义主路，名称加权）
      2. 稀疏检索（补充召回）：名称 BM25 取 top_k、含义 BM25 取 top_k，两路独立，
         用于召回稠密路漏掉的字面强匹配标准
      3. 三路 top_k 并集，按 standard_id 去重（稠密优先，稀疏补充漏检项）

    Args:
        query_name: 查询字段中文名
        query_meaning: 查询业务含义
        top_k: 每路返回数量（默认 10）

    Returns:
        合并去重后的结果列表，每条含:
        standard_id, name_text, meaning_text,
        dense_score, name_sparse_score, meaning_sparse_score,
        source("dense"/"name_sparse"/"meaning_sparse"/"sparse_both"/"both")
    """

    if collection_name is None:
        if field_type not in TYPE_COLLECTION_MAP:
            raise ValueError(
                f"不支持的字段类型: {field_type}，"
                f"支持的类型: {list(TYPE_COLLECTION_MAP.keys())}"
            )
        collection_name = TYPE_COLLECTION_MAP[field_type]

    if client is None:
        client = get_client()

    ensure_loaded(client, collection_name)

    output_fields = ["standard_id", "name_text", "meaning_text"]

    # 稠密子检索窗口：取 top_k 的 5 倍，含义子分按权重参与合并
    dense_sub_limit = max(top_k * 5, 50)
    # 稀疏(BM25)子检索窗口：名称/含义各直接截取前 top_k 条，无需扩大
    sparse_sub_limit = top_k

    # --- 1. 稠密检索 ---

    query_vecs = embed_texts([query_name, query_meaning], is_query=True)

    name_vec, meaning_vec = query_vecs[0], query_vecs[1]

    name_dense_res = client.search(
        collection_name=collection_name,
        data=[name_vec],
        anns_field="name_dense",
        limit=dense_sub_limit,
        output_fields=output_fields,
    )

    meaning_dense_res = client.search(
        collection_name=collection_name,
        data=[meaning_vec],
        anns_field="meaning_dense",
        limit=dense_sub_limit,
        output_fields=output_fields,
    )

    dense_map = {}
    for hit in name_dense_res[0]:
        sid = hit["standard_id"]
        dense_map[sid] = {
            "name_text": hit["entity"]["name_text"],
            "meaning_text": hit["entity"]["meaning_text"],
            "score": DENSE_NAME_WEIGHT * hit["distance"],
        }
    for hit in meaning_dense_res[0]:
        sid = hit["standard_id"]
        if sid in dense_map:
            dense_map[sid]["score"] += (1.0 - DENSE_NAME_WEIGHT) * hit["distance"]
        else:
            dense_map[sid] = {
                "name_text": hit["entity"]["name_text"],
                "meaning_text": hit["entity"]["meaning_text"],
                "score": (1.0 - DENSE_NAME_WEIGHT) * hit["distance"],
            }

    dense_top = sorted(dense_map.items(), key=lambda x: -x[1]["score"])[:top_k]

    # --- 2. 稀疏检索 (BM25)：名称/含义两路各取 top_k，作为稠密路的补充召回 ---
    name_sparse_res = client.search(
        collection_name=collection_name,
        data=[query_name],
        anns_field="name_sparse",
        limit=sparse_sub_limit,
        output_fields=output_fields,
    )

    meaning_sparse_res = client.search(
        collection_name=collection_name,
        data=[query_meaning],
        anns_field="meaning_sparse",
        limit=sparse_sub_limit,
        output_fields=output_fields,
    )

    # 名称路 top_k 与 含义路 top_k 各自独立（不再加权合并）
    name_sparse_top = [
        (h["standard_id"], h["distance"], h["entity"])
        for h in name_sparse_res[0][:top_k]
    ]
    meaning_sparse_top = [
        (h["standard_id"], h["distance"], h["entity"])
        for h in meaning_sparse_res[0][:top_k]
    ]

    # --- 3. 三路并集去重：稠密优先，稀疏名称/含义补充漏检项 ---
    results = {}

    for sid, info in dense_top:
        results[sid] = {
            "standard_id": sid,
            "name_text": info["name_text"],
            "meaning_text": info["meaning_text"],
            "dense_score": round(info["score"], 4),
            "name_sparse_score": 0.0,
            "meaning_sparse_score": 0.0,
            "source": "dense",
        }

    for sid, score, entity in name_sparse_top:
        if sid in results:
            results[sid]["name_sparse_score"] = round(score, 4)
            if results[sid]["source"] == "dense":
                results[sid]["source"] = "both"
            else:
                results[sid]["source"] = "sparse_both"
        else:
            results[sid] = {
                "standard_id": sid,
                "name_text": entity["name_text"],
                "meaning_text": entity["meaning_text"],
                "dense_score": 0.0,
                "name_sparse_score": round(score, 4),
                "meaning_sparse_score": 0.0,
                "source": "name_sparse",
            }

    for sid, score, entity in meaning_sparse_top:
        if sid in results:
            results[sid]["meaning_sparse_score"] = round(score, 4)
            cur = results[sid]["source"]
            if cur == "dense":
                results[sid]["source"] = "both"
            elif cur == "name_sparse":
                results[sid]["source"] = "sparse_both"
        else:
            results[sid] = {
                "standard_id": sid,
                "name_text": entity["name_text"],
                "meaning_text": entity["meaning_text"],
                "dense_score": 0.0,
                "name_sparse_score": 0.0,
                "meaning_sparse_score": round(score, 4),
                "source": "meaning_sparse",
            }

    return list(results.values())
