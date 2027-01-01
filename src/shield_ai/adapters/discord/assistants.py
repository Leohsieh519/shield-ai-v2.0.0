"""`/助理` 面板與表單（01 §5.11、#724）：建立、修改、刪除，以及「在這裡都用它」。

- 檢查、內容審查與儲存在 `assistants/custom.py`；這裡只有 Discord 的部分。
- 面板是 ephemeral，讀寫一律用按的人自己的 id，不能操作別人的助理。
- 表單的結果顯示在同一個面板上；沒有儲存時可以按「繼續編輯」，不用重打。
- 前綴指令 `&助理` 開不了 ephemeral 與輸入框，先回一顆「🔒 開啟（只有你看得到）」。
"""

from typing import Any

import discord
from discord import app_commands, ui
from discord.app_commands import locale_str

from shield_ai.adapters.discord.commands import ask_scope
from shield_ai.adapters.discord.inbound import user_ref
from shield_ai.adapters.discord.model_command import MAX_OPTIONS, Account
from shield_ai.adapters.discord.ui import ids, open_private, panel, theme
from shield_ai.adapters.discord.ui.open_private import PanelOpener
from shield_ai.agent.inbound import Scope
from shield_ai.assistants import AnyAssistant, AssistantDraft, StoredAssistant, UserAssistants
from shield_ai.assistants.custom import (
    DEFAULT_ICON,
    MAX_ICON,
    MAX_NAME,
    MAX_PER_USER,
    MAX_PERSONA,
    MISSING,
)
from shield_ai.providers.catalog import Catalog

PANEL = "assistants"
OPEN = "assistants"
"""`&助理` 的「🔒 開啟」按鈕的動作名稱。"""
OPEN_PROMPT = "🎭 你的助理只有你看得到，按下面的按鈕開啟。"
NOT_OPEN = "自訂助理目前沒有開放。"
PLAIN = "一般的輝盾 AI"
USAGE = (
    "可以直接用內建的，也可以建立自己的。每個助理各有自己的對話。\n"
    "-# 只用一次：`/問` 的「助理」欄位，或 `&問 -a 名稱 內容`"
)
CHECKING = "⏳ 正在檢查內容…"
USUAL_MODEL = "跟隨平常的模型"
USUAL = "usual"
EMPTY_DRAFT = AssistantDraft("", DEFAULT_ICON, "")


def _title(assistant: AnyAssistant) -> str:
    return f"{assistant.icon} {discord.utils.escape_markdown(assistant.name)}"


class AssistantPanel(ui.LayoutView):
    """`reload()` 讀資料並重畫；每次操作後都重新讀，面板開著時在別處改過也不會顯示舊的。"""

    def __init__(
        self, assistants: UserAssistants, catalog: Catalog, account: Account, scope: Scope
    ) -> None:
        super().__init__(timeout=panel.TIMEOUT_S)
        self._assistants, self._catalog, self._account = assistants, catalog, account
        self._scope = scope
        self._listed: list[AnyAssistant] = []
        """自己的加上內建的。"""
        self._chosen: AnyAssistant | None = None
        self._picked_key: str | None = None
        self._deleting = False
        """按過一次「刪除」，等第二次。"""
        self._unsaved: tuple[AssistantDraft, int | None] | None = None
        """沒有儲存的內容（與正在改的編號），「繼續編輯」時帶回表單。"""

    async def reload(self, user_id: int, notice: str | None = None) -> "AssistantPanel":
        self._listed = await self._assistants.available(user_id)
        self._chosen = await self._assistants.chosen(user_id, self._scope)
        return self.render(notice)

    def _picked(self) -> AnyAssistant | None:
        return next((a for a in self._listed if a.key == self._picked_key), None)

    def _full(self) -> bool:
        return sum(isinstance(a, StoredAssistant) for a in self._listed) >= MAX_PER_USER

    def render(self, notice: str | None = None) -> "AssistantPanel":
        self.clear_items()
        here = _title(self._chosen) if self._chosen else PLAIN
        head = ["## 🎭 自訂助理", f"這裡目前使用：**{here}**", USAGE]
        items: list[ui.Item[Any]] = [
            ui.TextDisplay("\n".join(head)),
            ui.ActionRow(self._select()),
        ]
        if (picked := self._picked()) is not None:
            items += [ui.Separator(), ui.TextDisplay(self._details(picked)), self._actions(picked)]
        items.append(ui.Separator())
        if notice is not None:
            items.append(ui.TextDisplay(notice))
        items.append(self._bottom())
        self.add_item(ui.Container(*items, accent_color=theme.BLUE))
        return self

    def _details(self, assistant: AnyAssistant) -> str:
        model = None if assistant.model_id is None else self._catalog.model(assistant.model_id)
        if model is None:
            name = USUAL_MODEL
        else:
            name = self._catalog.label(model)
            if not self._catalog.usable(model):
                name += "（目前停用，先用平常的模型）"
        return f"### {_title(assistant)}\n-# 模型：{name}\n{assistant.persona}"

    def _select(self) -> ui.Select["AssistantPanel"]:
        select = ui.Select[AssistantPanel](
            placeholder="選一個助理…",
            options=[
                discord.SelectOption(
                    # 圖示放在文字裡：`emoji` 欄位只收 Discord 認得的，不認得時整個面板會打不開
                    label=f"{a.icon} {a.name}",
                    value=a.key,
                    default=a.key == self._picked_key,
                )
                for a in self._listed
            ],
            custom_id="assistants:pick",
        )
        select.callback = self._pick  # type: ignore[method-assign]
        return select

    def _button(
        self,
        label: str,
        emoji: str,
        name: str,
        callback: Any,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        disabled: bool = False,
    ) -> ui.Button["AssistantPanel"]:
        button = ui.Button[AssistantPanel](
            label=label,
            emoji=emoji,
            custom_id=f"assistants:{name}",
            style=style,
            disabled=disabled,
        )
        button.callback = callback  # type: ignore[method-assign]
        return button

    def _actions(self, assistant: AnyAssistant) -> ui.ActionRow["AssistantPanel"]:
        used = self._chosen is not None and self._chosen.key == assistant.key
        primary, danger = discord.ButtonStyle.primary, discord.ButtonStyle.danger
        use = self._button("在這裡都用它", "📌", "use", self._use, primary, disabled=used)
        if not isinstance(assistant, StoredAssistant):
            full = self._full()
            return ui.ActionRow(
                use, self._button("複製一份來改", "📄", "copy", self._copy, disabled=full)
            )
        return ui.ActionRow(
            use,
            self._button("修改", "✏️", "edit", self._edit),
            self._button("確定刪除", "🗑", "delete", self._delete, danger)
            if self._deleting
            else self._button("刪除", "🗑", "delete", self._delete),
        )

    def _bottom(self) -> ui.ActionRow["AssistantPanel"]:
        row = ui.ActionRow(self._button("建立", "➕", "new", self._new, disabled=self._full()))
        if self._unsaved is not None:
            row.add_item(self._button("繼續編輯", "✏️", "retry", self._retry))
        if self._chosen is not None:
            row.add_item(self._button("這裡改回一般的輝盾", "↩️", "reset", self._reset))
        return row

    async def _pick(self, interaction: discord.Interaction) -> None:
        data: dict[str, Any] = dict(interaction.data or {})
        self._picked_key, self._deleting = str(data["values"][0]), False
        await self._show(interaction)

    async def _show(self, interaction: discord.Interaction, notice: str | None = None) -> None:
        view = await self.reload(interaction.user.id, notice)
        await interaction.response.edit_message(view=view)

    async def _use(self, interaction: discord.Interaction) -> None:
        self._deleting = False
        ok = await self._assistants.choose(interaction.user.id, self._scope, self._picked_key)
        done = "📌 之後你在這裡問的都由它回答，其他人和其他地方不受影響。"
        await self._show(interaction, done if ok else MISSING)

    async def _reset(self, interaction: discord.Interaction) -> None:
        await self._assistants.choose(interaction.user.id, self._scope, None)
        await self._show(interaction, "↩️ 這裡已經改回一般的輝盾 AI。")

    async def _delete(self, interaction: discord.Interaction) -> None:
        self._deleting = not self._deleting
        if self._deleting:
            await self._show(interaction, "再按一次「確定刪除」才會刪除，刪除後無法復原。")
            return
        picked = self._picked()
        assert isinstance(picked, StoredAssistant)  # 內建的沒有這顆按鈕
        deleted = await self._assistants.delete(interaction.user.id, picked.id)
        await self._show(interaction, "🗑 已刪除。" if deleted else MISSING)

    async def _new(self, interaction: discord.Interaction) -> None:
        await self._form(interaction, EMPTY_DRAFT, None)

    async def _edit(self, interaction: discord.Interaction) -> None:
        # 重新讀：面板開著的時候可能已經改過或刪除
        self._listed = await self._assistants.available(interaction.user.id)
        current = self._picked()
        if not isinstance(current, StoredAssistant):
            await self._show(interaction, MISSING)
            return
        await self._form(interaction, current, current.id)

    async def _copy(self, interaction: discord.Interaction) -> None:
        picked = self._picked()
        assert picked is not None  # 選了才有這顆按鈕
        await self._form(interaction, picked, None)

    async def _retry(self, interaction: discord.Interaction) -> None:
        assert self._unsaved is not None  # 有才有這顆按鈕
        await self._form(interaction, *self._unsaved)

    async def _form(
        self, interaction: discord.Interaction, draft: AssistantDraft, assistant_id: int | None
    ) -> None:
        models = await self._models(interaction, draft.model_id)
        await interaction.response.send_modal(AssistantModal(self, draft, assistant_id, models))

    async def _models(
        self, interaction: discord.Interaction, current: int | None
    ) -> list[discord.SelectOption]:
        """等級可以用的模型，原本選的排第一。

        最多列 24 個（Discord 的上限）。這裡只決定列出哪些，真正的限制在回合開始時檢查。
        """
        allowance = await self._account.allowance(
            interaction.user.id, interaction.guild_id, user_ref(interaction.user).role_ids
        )
        models = [
            m
            for m in self._catalog.chat_models()
            if m.id == current or allowance is None or allowance.allows(m.min_tier)
        ]
        models.sort(key=lambda m: m.id != current)
        usual = all(m.id != current for m in models)
        return [
            discord.SelectOption(label=USUAL_MODEL, value=USUAL, default=usual),
            *(
                discord.SelectOption(
                    label=self._catalog.label(m)[:100], value=str(m.id), default=m.id == current
                )
                for m in models[: MAX_OPTIONS - 1]
            ),
        ]

    async def submit(
        self, interaction: discord.Interaction, draft: AssistantDraft, assistant_id: int | None
    ) -> None:
        # 審查鏈換備援時可能超過 Discord 的 3 秒回應期限：先回應
        await interaction.response.edit_message(view=self.render(CHECKING))
        user_id = interaction.user.id
        if draft.model_id not in {None, *(m.id for m in self._catalog.chat_models())}:
            problem: str | None = "這個模型目前不能使用，請換一個。"
        else:
            problem = await self._assistants.save(
                user_id,
                draft,
                guild_id=interaction.guild_id,
                channel_id=interaction.channel_id or 0,
                assistant_id=assistant_id,
            )
        self._deleting = False
        self._unsaved = None if problem is None else (draft, assistant_id)
        if problem is None and assistant_id is None:
            # 剛建立的是編號最大的：直接選起來，接著就能按「在這裡都用它」
            newest = max(await self._assistants.owned(user_id), key=lambda a: a.id)
            self._picked_key = newest.key
        view = await self.reload(user_id, problem or "✅ 已儲存，只有你能用。")
        await interaction.edit_original_response(view=view)


class AssistantModal(ui.Modal):
    def __init__(
        self,
        opened: AssistantPanel,
        draft: AssistantDraft,
        assistant_id: int | None,
        models: list[discord.SelectOption],
    ) -> None:
        super().__init__(title="建立助理" if assistant_id is None else "修改助理")
        self._panel, self._id = opened, assistant_id
        self.name: ui.TextInput[Any] = ui.TextInput(
            label="名稱（不能有空白）",
            placeholder="英文老師",
            default=draft.name or None,
            max_length=MAX_NAME,
        )
        self.icon: ui.TextInput[Any] = ui.TextInput(
            label="圖示（一個表情符號）",
            default=draft.icon or None,
            required=False,
            max_length=MAX_ICON,
        )
        self.persona: ui.TextInput[Any] = ui.TextInput(
            label="個性與專長",
            style=discord.TextStyle.paragraph,
            placeholder="你是有耐心的英文老師。先糾正我的句子，再用簡單的中文說明原因，最後出一題練習。",
            default=draft.persona or None,
            max_length=MAX_PERSONA,
        )
        self.model = ui.Select[Any](options=models, custom_id="assistants:model")
        self.add_item(self.name)
        self.add_item(self.icon)
        self.add_item(self.persona)
        self.add_item(ui.Label(text="模型", component=self.model))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        model = self.model.values[0]
        draft = AssistantDraft(
            self.name.value,
            self.icon.value.strip() or DEFAULT_ICON,
            self.persona.value,
            None if model == USUAL else int(model),
        )
        await self._panel.submit(interaction, draft, self._id)


def make_assistants_opener(
    assistants: UserAssistants, catalog: Catalog, account: Account
) -> PanelOpener:
    async def open_panel(interaction: discord.Interaction) -> None:
        scope = ask_scope(interaction)
        if not await assistants.enabled(interaction.user.id, scope):
            await interaction.response.send_message(NOT_OPEN, ephemeral=True)
            return
        view = AssistantPanel(assistants, catalog, account, scope)
        await interaction.response.send_message(
            view=await view.reload(interaction.user.id), ephemeral=True
        )

    return open_panel


def open_prompt() -> ui.LayoutView:
    return open_private.open_prompt(open_custom_id(), OPEN_PROMPT)


def open_custom_id() -> str:
    return ids.encode(OPEN, PANEL)


def make_open_button(open_panel: PanelOpener) -> type[ui.DynamicItem[ui.Button[Any]]]:
    return open_private.make_open_button(OPEN, PANEL, open_panel)


def make_assistants_command(open_panel: PanelOpener) -> app_commands.Command[Any, ..., None]:
    @app_commands.command(
        name=locale_str("assistant", zh_TW="助理"),
        description="建立自己的助理（個性、專長、模型），選擇在這裡用哪一個",
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def assistant(interaction: discord.Interaction) -> None:
        await open_panel(interaction)

    return assistant
