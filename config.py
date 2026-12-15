"""配置文件 -- LLM API Key、模型参数等全局配置。



使用方式：

  1. 直接修改下方 API_KEY 的值

  2. 或者在项目根目录创建 .env 文件，写入 API_KEY=你的key

"""



import os

# 禁止 transformers 导入 TensorFlow（h5py 与 NumPy 2.x 二进制不兼容）
# 必须在所有可能触发 transformers 导入的模块之前设置
# huggingface_hub 会在 import 时缓存端点配置，HF 镜像相关环境变量同样必须提前设置
os.environ.setdefault("TRANSFORMERS_NO_TF", "1")
os.environ.setdefault("USE_TF", "0")
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")



from dotenv import load_dotenv



load_dotenv()



# ============================================================

# LLM 配置 -- 火山引擎 coding plan 

# ============================================================



# API Key（从 .env 文件读取，切勿硬编码在代码中）

API_KEY = os.getenv("API_KEY", "")



# OpenAI 兼容接口地址

BASE_URL = os.getenv("BASE_URL", "https://ark.cn-beijing.volces.com/api/plan/v3")



# 模型名称

LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-v4.1-flash")



# LLM 生成参数

LLM_TEMPERATURE = 0.1  # 低温度确保判断结果稳定一致

LLM_MAX_TOKENS = 100000



# 批处理大小：每次 LLM 调用处理的行数（quality_check 使用）
BATCH_SIZE = 10

# 落标处理批处理大小：standard_mapping / enum_standard_mapping 每次 LLM 调用处理的行数
# （enum_standard_mapping 复用 standard_mapping 的 LLM 调用，二者一致）
STANDARD_MAPPING_BATCH_SIZE = int(os.getenv('STANDARD_MAPPING_BATCH_SIZE', '5'))

# 增量写盘间隔：每处理完多少行输入，写一次输出 Excel（大输入时便于提前看到中间结果）
WRITE_INTERVAL_ROWS = int(os.getenv('WRITE_INTERVAL_ROWS', '100'))



# ============================================================
# LLM 重试与超时（按错误类型分别设定，见 common/llm_client.py）
# ============================================================

# 单次请求的读超时（秒）。实测成功调用最长约 157 秒，故留 2 倍余量。
# 该值只限制"等模型返回"的时间，不代表总耗时上限。
LLM_REQUEST_TIMEOUT = int(os.getenv('LLM_REQUEST_TIMEOUT', '300'))

# 建连超时（秒）。连接层问题应快速失败，不应陪着等读超时。
LLM_CONNECT_TIMEOUT = int(os.getenv('LLM_CONNECT_TIMEOUT', '15'))

# 未分类错误的默认重试次数（兜底，正常不会用到）
MAX_RETRIES = int(os.getenv('LLM_MAX_RETRIES', '5'))

# 超时 / 连接中断类
LLM_TIMEOUT_RETRIES = int(os.getenv('LLM_TIMEOUT_RETRIES', '3'))

# 结构化输出格式抖动（function call 未触发、Schema 解析失败）—— 1 秒快重试
LLM_FORMAT_RETRIES = int(os.getenv('LLM_FORMAT_RETRIES', '5'))

# 限流（429）—— 需要冷却，退避比超时更长
LLM_RATELIMIT_RETRIES = int(os.getenv('LLM_RATELIMIT_RETRIES', '3'))


# ============================================================
# LLM 批次容错（见 common/llm_batch.py）
# ============================================================

# 整批失败后的补跑轮数（0 = 不补跑）
BATCH_RETRY_ROUNDS = int(os.getenv('BATCH_RETRY_ROUNDS', '1'))

# 批次成功但少返回若干行时，批内补跑的最大轮数
MISSING_ROWS_RETRY_ROUNDS = int(os.getenv('MISSING_ROWS_RETRY_ROUNDS', '2'))

# 批内补跑后仍缺失的行，逐行补跑的最大轮数（0 = 关闭；只在漏行后触发，避免额外请求）
MISSING_ROW_SINGLE_RETRY_ROUNDS = int(os.getenv('MISSING_ROW_SINGLE_RETRY_ROUNDS', '1'))

# 熔断：连续多少个批次失败即判定 LLM 不可用（抓"整个端点挂掉"）
BATCH_ABORT_CONSECUTIVE = int(os.getenv('BATCH_ABORT_CONSECUTIVE', '5'))

# 熔断：失败批次占比阈值（抓"间歇性大面积失败"）
BATCH_ABORT_RATIO = float(os.getenv('BATCH_ABORT_RATIO', '0.5'))

# 熔断：启用占比判据前至少已执行多少批（样本量下限，避免小样本误判）
BATCH_ABORT_MIN_SAMPLES = int(os.getenv('BATCH_ABORT_MIN_SAMPLES', '20'))

# 熔断：连续多少个批次空返回即判定模型输出系统性异常（抓"返回成功但 results 为空"）
BATCH_EMPTY_ABORT_CONSECUTIVE = int(os.getenv('BATCH_EMPTY_ABORT_CONSECUTIVE', '2'))

# 熔断：空返回批次占比阈值（抓"间歇性空返回"）
BATCH_EMPTY_ABORT_RATIO = float(os.getenv('BATCH_EMPTY_ABORT_RATIO', '0.5'))

# 熔断：启用空返回占比判据前至少已执行多少批
BATCH_EMPTY_ABORT_MIN_SAMPLES = int(os.getenv('BATCH_EMPTY_ABORT_MIN_SAMPLES', '3'))





# ============================================================

# Milvus 向量库配置

# ============================================================



MILVUS_URI = os.getenv('MILVUS_URI', '')

MILVUS_TOKEN = os.getenv('MILVUS_TOKEN', '')

# milvus-lite 本地库文件路径（如 ./milvus_lite.db）；非空时使用本地模式。
# 注意：不能复用 MILVUS_URI 承载本地路径——pymilvus 在 import 时会读取该环境变量，
# 本地文件路径会被其视为非法 URI 并抛 ConnectionConfigException。
MILVUS_LITE_DB = os.getenv('MILVUS_LITE_DB', '')

MILVUS_COLLECTION = os.getenv('MILVUS_COLLECTION', 'dict_non_enum')

# 按字段所属类型分 collection 存储，检索时只在对应类型的 collection 里搜
TYPE_COLLECTION_MAP = {
    "编码类": "dict_encode",
    "文本类": "dict_text",
    "数值类": "dict_number",
    "日期时间类": "dict_datetime",
    "标志类": "dict_flag",
}

# 检索权重配置：稠密路 名称/含义 子分合并权重（name + meaning = 1）
# 字段名是选标准的主信号，名称权重应高于含义；稀疏路不合并，名称/含义各取 top_k 再并集
DENSE_NAME_WEIGHT = float(os.getenv('DENSE_NAME_WEIGHT', '0.6'))



# 代理配置：VPN/梯子场景下 gRPC 需要走 HTTP 代理隧道

# auto = 自动检测系统代理；none = 不使用代理；或直接填写代理地址

MILVUS_PROXY = os.getenv('MILVUS_PROXY', 'auto')



# 向量模型配置（bge-large-zh-v1.5）

EMBED_MODEL_NAME = os.getenv('EMBED_MODEL_NAME', 'BAAI/bge-large-zh-v1.5')

EMBED_DIMENSION = 1024

EMBED_QUERY_INSTRUCTION = '为这个句子生成表示以用于检索相关文章：'
# 向量化设备：cpu 或 cuda（有 GPU 时设为 cuda 可大幅加速）
EMBED_DEVICE = os.getenv('EMBED_DEVICE', 'cpu')


# 全量字典文件路径（用于候选标准信息回填）
DICTIONARY_PATH = os.path.join(os.path.dirname(__file__), 'data', 'dictionary_mock', '全量字典_最终.xlsx')


# ============================================================
# 枚举落标（enum_standard_mapping）配置
# ============================================================

# 枚举值码值向量集合名
ENUM_VALUE_COLLECTION = os.getenv('ENUM_VALUE_COLLECTION', 'dict_enum_values')

# 码值相似度阈值：单条码值向量检索相似度 >= 该值计为"命中"
ENUM_VALUE_MATCH_THRESHOLD = float(os.getenv('ENUM_VALUE_MATCH_THRESHOLD', '0.80'))

# 召回筛选后保留的枚举代码数量：得分排序取前 N
ENUM_RECALL_TOP_N = int(os.getenv('ENUM_RECALL_TOP_N', '5'))

# 每条码值检索返回条数（top_k，需覆盖同文本在多个枚举代码中的分布）
ENUM_VALUE_SEARCH_TOP_K = int(os.getenv('ENUM_VALUE_SEARCH_TOP_K', '300'))

# 淘汰线：score < floor(n/2)+1 的枚举代码出局（代码内计算，无需配置）
