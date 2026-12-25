"""內建廠商清單（#104）：每家固定一個 base URL 和放金鑰的環境變數 `<廠商>_API_KEYS`。

- 金鑰依廠商分開，沒有共用的「主 key」；多把金鑰用逗號分隔，KeyPool 輪替。
- `adapter` 是 None 的廠商還沒有適配器（05 §1.1），列出來只是讓 `.env.example` 和
  `/admin` 知道之後會支援。
- base URL 用國際版（2026-12-09 對照各家官方文件）。
"""

from dataclasses import dataclass
from typing import Literal

from shield_ai.providers import balance
from shield_ai.storage.catalog import NewModel


@dataclass(frozen=True, slots=True)
class Vendor:
    name: str
    """目錄裡的供應商名稱（`providers.name`）。"""
    label: str
    base_url: str
    key_env: str
    adapter: str | None = "openai_chat"
    price_schedule: Literal["flat", "deepseek"] = "flat"
    """只有 DeepSeek 官方端點有離峰價（05 §7）。"""
    key_rpm: int | None = None
    """每把金鑰每分鐘的請求上限；None 是不限（#116）。"""
    key_parallel: int | None = None
    """每把金鑰同時最多幾個模型請求，多的先排隊；None 是不限（#617）。"""
    max_output: int | None = None
    """每次請求要的輸出上限；None 是不送，用供應商的預設（#581）。"""
    lookup: balance.Lookup | None = None
    """Developer 手動查額度的端點與解析器（#303）。"""


VENDORS: tuple[Vendor, ...] = (
    Vendor(
        "deepseek",
        "DeepSeek",
        "https://api.deepseek.com",
        "DEEPSEEK_API_KEYS",
        price_schedule="deepseek",
        lookup=balance.Lookup("/user/balance", balance.deepseek),
    ),
    Vendor(
        "qwen",
        "Qwen（阿里雲國際版）",
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "QWEN_API_KEYS",
    ),
    Vendor("kimi", "Kimi（Moonshot 國際版）", "https://api.moonshot.ai/v1", "MOONSHOT_API_KEYS"),
    Vendor("glm", "GLM（Z.ai）", "https://api.z.ai/api/paas/v4", "ZAI_API_KEYS"),
    Vendor(
        "openrouter",
        "OpenRouter",
        "https://openrouter.ai/api/v1",
        "OPENROUTER_API_KEYS",
        lookup=balance.Lookup("/key", balance.openrouter),
    ),
    Vendor("agnes", "Agnes", "https://apihub.agnes-ai.com/v1", "AGNES_API_KEYS"),
    Vendor(
        "nvidia-nim",
        "NVIDIA NIM",
        "https://integrate.api.nvidia.com/v1",
        "NVIDIA_NIM_API_KEYS",
        key_rpm=40,  # 免費金鑰每把 40 RPM（#116）
    ),
    Vendor("xai", "xAI（Grok）", "https://api.x.ai/v1", "XAI_API_KEYS", adapter="xai"),
    Vendor(
        "aither",
        "Aither",
        "https://api.aither.kairolab.lol/v1",
        "AITHER_API_KEYS",
        key_parallel=3,  # 超過的會等約 15 秒後被拒絕（2026-12-25）
        max_output=32_768,  # 官網寫的最大值；不送時只有 8192，整份報告會寫到一半被切掉
        lookup=balance.Lookup("/usage", balance.aither),
    ),
    Vendor(
        "anthropic",
        "Anthropic（Claude）",
        "https://api.anthropic.com",
        "ANTHROPIC_API_KEYS",
        adapter="anthropic",
    ),
    Vendor(
        "gemini",
        "Google Gemini",
        "https://generativelanguage.googleapis.com/v1beta",
        "GEMINI_API_KEYS",
        adapter="gemini",
    ),
    Vendor(
        "openai",
        "OpenAI",
        "https://api.openai.com/v1",
        "OPENAI_API_KEYS",
        adapter="openai_responses",
    ),
)

STARTER_MODELS: dict[str, tuple[str, NewModel]] = {
    "deepseek": (
        "default",
        # 價格（USD / 每百萬 token）：官方 deepseek-flash 尖峰價（2026-12-06 查證，05 §7）
        NewModel("deepseek-flash", "DeepSeek Flash", "chat", 0.3, 1.2, 0.006),
    ),
    "nvidia-nim": (
        "moderation",
        NewModel(
            "nvidia/llama-3.1-nemotron-safety-guard-8b-v3",
            "Nemotron Safety Guard 8B",
            "moderation",
        ),
    ),
}
"""第一次啟動時，有金鑰的廠商先建這個模型並設成角色（只填兩把金鑰就能用，和之前一樣）。"""
