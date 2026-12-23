"""`remember` / `recall` / `forget` 共用的規則與文字（10 §4.1、§5.3、§6）；三個工具各一個檔案。

- 一律用 `ctx.user` 的記憶：只會讀寫下指令者本人的記憶。
- 可見範圍照 `ctx.scope`：伺服器裡讀不到、也刪不到 `dm_only` 的記憶。
- `/無痕` 期間三個工具都不動記憶。
- 讀過外部內容的回合（`TurnWrites.external`）`remember` / `forget` 不寫入（#137 記憶投毒防護）：
  回錯誤，請模型告訴使用者下一則訊息再說一次。`watch_external` 負責標記外部內容。
- 記憶是使用者本人說過的話，包在 `<user_memory>` 裡，不當成外部的不可信內容（10 §5.1）。
"""

from dataclasses import replace

from pydantic import BaseModel

from shield_ai.memory.profile import Profile, ProfileStore
from shield_ai.memory.writes import TurnWrites
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec

INCOGNITO = "使用者開啟了無痕模式：不讀取也不寫入記憶。"
EXTERNAL = (
    "這一回合讀過外部內容（網頁、搜尋結果、檔案等），為了避免被外部內容誘導，這回合不能改動記憶。"
    "請告訴使用者：如果真的要記住或忘記某件事，請在下一則訊息再說一次。"
)
MAX_CONTENT = 200
MEMORY_OFF = (
    "使用者在 /設定 關閉了記憶、對話保留選「不保存」，或公開頻道不使用記憶："
    "這裡不讀取也不寫入記憶。"
)
UNTRUSTED_TAG = "<untrusted_content"
"""`ToolResult.untrusted` 包起來的結果的開頭（例如 `read_attachment` 讀到的檔案）。"""


async def profile_of(profiles: ProfileStore | None, user_id: int) -> Profile:
    """`/設定` 的記憶開關；`profiles` 是 None 時當成預設（測試用）。"""
    return Profile() if profiles is None else await profiles.get(user_id)


def watch_external(tools: list[ToolSpec], writes: TurnWrites) -> list[ToolSpec]:
    """`READ_EXTERNAL` 的工具執行前、或任何工具回傳不可信內容後，把這回合標成讀過外部內容。"""

    def watched(spec: ToolSpec) -> ToolSpec:
        async def func(args: BaseModel, ctx: ToolContext) -> ToolResult:
            if spec.risk is Risk.READ_EXTERNAL:
                writes.mark_external(ctx.session_id)
            result = await spec.func(args, ctx)
            if result.content.startswith(UNTRUSTED_TAG):
                writes.mark_external(ctx.session_id)
            return result

        return replace(spec, func=func)

    return [watched(t) for t in tools]
