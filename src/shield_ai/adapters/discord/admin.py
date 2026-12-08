"""開發者面板 `/admin` 的「🤖 模型」頁（05 §2、#90 PR 4a）。

- 只註冊在 `DEV_GUILD_ID`（D19），只有 Discord 應用程式的擁有者能用（#65 決定 4），
  回覆都是 ephemeral。
- 修改都經過 `Catalog`：寫進 DB 後重新載入，不用重啟就生效。
- 每次變更寫結構化日誌（誰、什麼動作、哪個項目），不含金鑰；稽核表是 P2。
- 面板是一般的（非持久）view：bot 重啟後舊面板的按鈕失效，重新 `/admin` 即可。

角色設定與 🧪 測試在 PR 4b。
"""

from collections.abc import Awaitable, Callable
from typing import Any

import discord
import structlog
from discord import app_commands, ui
from discord.ext import commands
from sqlalchemy.exc import IntegrityError

from shield_ai.adapters.discord.ui import theme
from shield_ai.providers.base import ProviderError
from shield_ai.providers.catalog import Catalog
from shield_ai.providers.discovery import Discovered
from shield_ai.providers.keypool import KEY_ENV_NAME
from shield_ai.storage.catalog import NewModel, NewProvider, ProviderRecord

log = structlog.get_logger(__name__)

Discover = Callable[[ProviderRecord], Awaitable[list[Discovered]]]
"""供應商 → `/models` 的結果（金鑰由呼叫端從 `KeyPool` 取）。"""

ADAPTER = "openai_chat"
"""P1 只有這個適配器。"""
ROLES = ("default", "moderation")
KINDS = ("chat", "moderation")
PANEL_TIMEOUT_S = 14 * 60
"""ephemeral 面板靠 interaction 編輯，15 分鐘後就改不了。"""
PAGE_CHARS = 3500
MAX_OPTIONS = 25
DENIED = "⛔ 只有 bot 的擁有者可以使用 /admin。"


async def is_owner(interaction: discord.Interaction) -> bool:
    client = interaction.client
    return isinstance(client, commands.Bot) and await client.is_owner(interaction.user)


def _audit(interaction: discord.Interaction, action: str, **target: Any) -> None:
    log.info("admin_change", user_id=interaction.user.id, action=action, **target)


def _selected(interaction: discord.Interaction) -> str:
    """下拉選單選到的第一個值。"""
    data: dict[str, Any] = dict(interaction.data or {})
    return str((data.get("values") or [""])[0])


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def page_text(catalog: Catalog) -> str:
    lines = ["## 🤖 模型目錄"]
    for p in catalog.providers():
        state = "🟢" if p.enabled else "⚫ 停用"
        keys = len(catalog.key_pool(p.id))
        lines.append(f"### {state} {p.name}")
        lines.append(f"`{p.base_url}` · 金鑰 `{p.key_ref}`（{keys} 把）")
        for m in catalog.models(p.id):
            mark = "🟢" if m.enabled else "⚫"
            price = (
                f"${m.price_in:g} / ${m.price_out:g}" if m.price_in or m.price_out else "未填價格"
            )
            lines.append(f"- {mark} {m.display_name} `{m.model_id}` · {m.kind} · {price}")
    lines.append("### 角色")
    for role in ROLES:
        chain = " → ".join(m.display_name for m in catalog.role(role)) or "（沒有可用的模型）"
        lines.append(f"- `{role}`：{chain}")
    lines.append("-# `moderation` 角色改了要重啟 bot 才會生效。")
    lines.append("-# 價格是每百萬 token 的 USD（輸入 / 輸出）。")
    return _clip("\n".join(lines), PAGE_CHARS)


def toggle_options(catalog: Catalog) -> list[discord.SelectOption]:
    options = []
    for p in catalog.providers():
        verb = "停用" if p.enabled else "啟用"
        options.append(
            discord.SelectOption(label=f"{verb}供應商 {p.name}"[:100], value=f"p:{p.id}")
        )
        for m in catalog.models(p.id):
            verb = "停用" if m.enabled else "啟用"
            options.append(
                discord.SelectOption(label=f"{verb} {m.display_name}"[:100], value=f"m:{m.id}")
            )
    return options[:MAX_OPTIONS]


def parse_prices(text: str) -> tuple[float, float, float]:
    """「輸入 / 輸出 / 快取命中」，每百萬 token；快取命中可省略（等於 0）。"""
    parts = [p.strip() for p in text.replace("，", "/").replace(",", "/").split("/") if p.strip()]
    if not 2 <= len(parts) <= 3:
        raise ValueError("價格要填「輸入 / 輸出」或「輸入 / 輸出 / 快取命中」")
    values = [float(p.lstrip("$")) for p in parts]
    if any(v < 0 for v in values):
        raise ValueError("價格不能是負的")
    return values[0], values[1], values[2] if len(values) == 3 else 0.0


def pick_options(
    found: list[Discovered], existing: set[str], keyword: str = ""
) -> list[discord.SelectOption]:
    """還沒加入的模型（可以用關鍵字篩選），最多 25 個。"""
    keyword = keyword.strip().lower()
    return [
        discord.SelectOption(label=d.model_id[:100], value=d.model_id[:100])
        for d in found
        if d.model_id not in existing and keyword in d.model_id.lower()
    ][:MAX_OPTIONS]


class _OwnerOnly:
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if await is_owner(interaction):
            return True
        await interaction.response.send_message(DENIED, ephemeral=True)
        return False


class ModelsPanel(_OwnerOnly, ui.LayoutView):
    def __init__(self, catalog: Catalog, discover: Discover) -> None:
        super().__init__(timeout=PANEL_TIMEOUT_S)
        self.catalog = catalog
        self.discover = discover
        self.origin: discord.Interaction | None = None
        """開面板的 interaction：其他步驟改完後用它更新面板。"""
        self.render()

    def render(self) -> "ModelsPanel":
        self.clear_items()
        add = ui.Button[ModelsPanel](
            label="➕ 新增供應商",
            style=discord.ButtonStyle.secondary,
            custom_id="admin:add_provider",
        )
        add.callback = self._add_provider  # type: ignore[method-assign]
        explore = ui.Button[ModelsPanel](
            label="🔍 新增模型", style=discord.ButtonStyle.primary, custom_id="admin:explore"
        )
        explore.callback = self._explore  # type: ignore[method-assign]
        items: list[ui.Item[ModelsPanel]] = [
            ui.TextDisplay(page_text(self.catalog)),
            ui.ActionRow(explore, add),
        ]
        if options := toggle_options(self.catalog):
            toggle = ui.Select[ModelsPanel](
                placeholder="啟用 / 停用…", options=options, custom_id="admin:toggle"
            )
            toggle.callback = self._toggle  # type: ignore[method-assign]
            items.append(ui.ActionRow(toggle))
        self.add_item(ui.Container(*items, accent_color=theme.SLATE_BLUE))
        return self

    async def refresh(self) -> None:
        if self.origin is None:
            return
        try:
            await self.origin.edit_original_response(view=self.render())
        except discord.HTTPException as exc:
            log.warning("更新 /admin 面板失敗", status=exc.status)

    async def _add_provider(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ProviderModal(self))

    async def _explore(self, interaction: discord.Interaction) -> None:
        providers = [p for p in self.catalog.providers() if p.enabled]
        if not providers:
            await interaction.response.send_message("請先新增或啟用供應商。", ephemeral=True)
            return
        await interaction.response.send_message(view=ProviderPick(self, providers), ephemeral=True)

    async def _toggle(self, interaction: discord.Interaction) -> None:
        kind, _, raw = _selected(interaction).partition(":")
        item_id = int(raw)
        if kind == "p" and (p := self.catalog.provider(item_id)) is not None:
            await self.catalog.set_provider_enabled(item_id, not p.enabled)
            _audit(interaction, "provider_enabled", provider=p.name, enabled=not p.enabled)
        elif kind == "m" and (m := self.catalog.model(item_id)) is not None:
            await self.catalog.set_model_enabled(item_id, not m.enabled)
            _audit(interaction, "model_enabled", model=m.model_id, enabled=not m.enabled)
        await interaction.response.edit_message(view=self.render())


class ProviderModal(_OwnerOnly, ui.Modal, title="新增供應商"):
    name: ui.TextInput["ProviderModal"] = ui.TextInput(label="名稱", max_length=50)
    base_url: ui.TextInput["ProviderModal"] = ui.TextInput(
        label="Base URL（OpenAI 相容）", placeholder="https://api.example.com/v1"
    )
    key_env: ui.TextInput["ProviderModal"] = ui.TextInput(
        label="放金鑰的環境變數名稱（不是金鑰）",
        max_length=64,
        placeholder="QWEN_API_KEYS",
    )

    def __init__(self, panel: ModelsPanel) -> None:
        super().__init__()
        self._panel = panel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        name, base_url, key_env = (
            self.name.value.strip(),
            self.base_url.value.strip(),
            self.key_env.value.strip(),
        )
        if not base_url.startswith("https://"):
            await interaction.response.send_message("Base URL 要用 https://。", ephemeral=True)
            return
        if not KEY_ENV_NAME.fullmatch(key_env):
            await interaction.response.send_message(
                "環境變數名稱只能有大寫英文、數字和底線，而且要以 `_API_KEY` 或 `_API_KEYS` "
                "結尾（例如 `QWEN_API_KEYS`）。"
                "請填名稱，金鑰本身放在主機的 `.env`。",
                ephemeral=True,
            )
            return
        try:
            await self._panel.catalog.add_provider(
                NewProvider(name, ADAPTER, base_url, key_env, ())
            )
        except IntegrityError:
            await interaction.response.send_message(f"已經有叫「{name}」的供應商。", ephemeral=True)
            return
        _audit(interaction, "provider_added", provider=name, base_url=base_url, key_env=key_env)
        await interaction.response.edit_message(view=self._panel.render())


class ProviderPick(_OwnerOnly, ui.LayoutView):
    """🔍 第一步：選供應商。"""

    def __init__(self, panel: ModelsPanel, providers: list[ProviderRecord]) -> None:
        super().__init__(timeout=PANEL_TIMEOUT_S)
        self._panel = panel
        self._providers = {p.id: p for p in providers}
        select = ui.Select[ProviderPick](
            placeholder="要在哪個供應商底下新增模型？",
            custom_id="admin:pick_provider",
            options=[
                discord.SelectOption(label=p.name[:100], value=str(p.id))
                for p in providers[:MAX_OPTIONS]
            ],
        )
        select.callback = self._picked  # type: ignore[method-assign]
        self.add_item(ui.Container(ui.ActionRow(select), accent_color=theme.SLATE_BLUE))

    async def _picked(self, interaction: discord.Interaction) -> None:
        provider = self._providers[int(_selected(interaction))]
        await interaction.response.defer()
        try:
            found = await self._panel.discover(provider)
            note = f"從 `/models` 找到 {len(found)} 個模型。"
        except ProviderError as exc:
            found, note = [], f"⚠️ 取得模型清單失敗（{exc}），可以手動輸入模型 ID。"
        await interaction.edit_original_response(view=ModelPick(self._panel, provider, found, note))


class ModelPick(_OwnerOnly, ui.LayoutView):
    """🔍 第二步：從 `/models` 的清單選，或手動輸入。"""

    def __init__(
        self,
        panel: ModelsPanel,
        provider: ProviderRecord,
        found: list[Discovered],
        note: str,
        keyword: str = "",
    ) -> None:
        super().__init__(timeout=PANEL_TIMEOUT_S)
        self._panel, self._provider, self._found = panel, provider, found
        existing = {m.model_id for m in panel.catalog.models(provider.id)}
        options = pick_options(found, existing, keyword)
        hint = f"（篩選：{keyword}）" if keyword else ""
        items: list[ui.Item[ModelPick]] = [
            ui.TextDisplay(f"**{provider.name}**：{note}{hint}\n列出還沒加入的前 25 個。")
        ]
        if options:
            select = ui.Select[ModelPick](
                placeholder="選一個模型", options=options, custom_id="admin:pick_model"
            )
            select.callback = self._picked  # type: ignore[method-assign]
            items.append(ui.ActionRow(select))
        manual = ui.Button[ModelPick](
            label="✏️ 手動輸入", style=discord.ButtonStyle.secondary, custom_id="admin:manual"
        )
        manual.callback = self._manual  # type: ignore[method-assign]
        buttons: list[ui.Button[ModelPick]] = [manual]
        if found:
            search = ui.Button[ModelPick](
                label="🔎 篩選", style=discord.ButtonStyle.secondary, custom_id="admin:search"
            )
            search.callback = self._search  # type: ignore[method-assign]
            buttons.insert(0, search)
        items.append(ui.ActionRow(*buttons))
        self.add_item(ui.Container(*items, accent_color=theme.SLATE_BLUE))

    async def _picked(self, interaction: discord.Interaction) -> None:
        model_id = _selected(interaction)
        found = next((d for d in self._found if d.model_id[:100] == model_id), None)
        await interaction.response.send_modal(
            ModelModal(self._panel, self._provider, found or Discovered(model_id))
        )

    async def _manual(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ModelModal(self._panel, self._provider, None))

    async def _search(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(SearchModal(self))

    def filtered(self, keyword: str) -> "ModelPick":
        note = f"從 `/models` 找到 {len(self._found)} 個模型。"
        return ModelPick(self._panel, self._provider, self._found, note, keyword)


class SearchModal(_OwnerOnly, ui.Modal, title="篩選模型"):
    keyword: ui.TextInput["SearchModal"] = ui.TextInput(label="模型 ID 包含", max_length=100)

    def __init__(self, pick: ModelPick) -> None:
        super().__init__()
        self._pick = pick

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(view=self._pick.filtered(self.keyword.value))


class ModelModal(_OwnerOnly, ui.Modal, title="新增模型"):
    def __init__(
        self, panel: ModelsPanel, provider: ProviderRecord, found: Discovered | None
    ) -> None:
        super().__init__()
        self._panel, self._provider = panel, provider
        price = ""
        if found is not None and found.price_in is not None and found.price_out is not None:
            price = f"{found.price_in:g} / {found.price_out:g}"
        self.model_id: ui.TextInput[ModelModal] = ui.TextInput(
            label="模型 ID", default=found.model_id if found else None, max_length=200
        )
        self.display_name: ui.TextInput[ModelModal] = ui.TextInput(
            label="顯示名稱",
            default=(found.name or found.model_id)[:100] if found else None,
            max_length=100,
        )
        self.kind: ui.TextInput[ModelModal] = ui.TextInput(
            label="種類（chat 或 moderation）", default="chat", max_length=20
        )
        self.prices: ui.TextInput[ModelModal] = ui.TextInput(
            label="每百萬 token 價格 USD（輸入 / 輸出 / 快取）",
            placeholder="0.3 / 1.2 / 0.006",
            default=price or None,
        )
        for item in (self.model_id, self.display_name, self.kind, self.prices):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        kind = self.kind.value.strip().lower()
        if kind not in KINDS:
            await interaction.response.send_message("種類要填 chat 或 moderation。", ephemeral=True)
            return
        try:
            price_in, price_out, cache_hit = parse_prices(self.prices.value)
        except ValueError as exc:
            await interaction.response.send_message(f"價格格式不對：{exc}", ephemeral=True)
            return
        model = NewModel(
            self.model_id.value.strip(),
            self.display_name.value.strip(),
            kind,
            price_in,
            price_out,
            cache_hit,
        )
        try:
            await self._panel.catalog.add_model(self._provider.id, model)
        except IntegrityError:
            await interaction.response.send_message(
                "這個供應商底下已經有這個模型。", ephemeral=True
            )
            return
        _audit(interaction, "model_added", provider=self._provider.name, model=model.model_id)
        # Components V2 的訊息不能改回純文字，用一個只有文字的 view
        done = ui.LayoutView()
        done.add_item(ui.TextDisplay(f"✅ 已新增 **{model.display_name}**，不用重啟就能使用。"))
        await interaction.response.edit_message(view=done)
        await self._panel.refresh()


def make_admin_command(
    catalog: Catalog, discover: Discover
) -> app_commands.Command[Any, ..., None]:
    @app_commands.command(name="admin", description="開發者面板：模型目錄")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def admin(interaction: discord.Interaction) -> None:
        if not await is_owner(interaction):
            await interaction.response.send_message(DENIED, ephemeral=True)
            return
        panel = ModelsPanel(catalog, discover)
        panel.origin = interaction
        await interaction.response.send_message(view=panel, ephemeral=True)

    return admin
