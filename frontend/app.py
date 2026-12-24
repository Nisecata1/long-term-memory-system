import copy
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import quote

from nicegui import app, ui

from .client import ApiError, MemoryClient

KINDS = {"conversation": "会话", "fact": "事实"}
VIEWS = {
    "search": ("搜索", "search", None),
    "conversations": ("会话", "chat_bubble_outline", "conversation"),
    "facts": ("事实", "lightbulb_outline", "fact"),
}
CREATE_TOOLS = {"conversation": "save_conversation", "fact": "save_fact"}


class Workspace:
    def __init__(self, record_id: str | None = None) -> None:
        self.api = MemoryClient()
        self.initial_record = record_id
        self.view = "search"
        self.page = 1
        self.selected: dict[str, Any] | None = None
        self.detail: dict[str, Any] | None = None
        self.message_page = 0
        self.load_generation = 0
        self.detail_generation = 0
        self.status_busy = False
        self.nav_buttons: dict[str, Any] = {}

    def mount(self) -> None:
        ui.add_css(Path(__file__).with_name("styles.css").read_text(encoding="utf-8"))
        with ui.element("div").classes("memory-shell"):
            with ui.element("aside").classes("memory-nav"):
                with ui.row().classes("brand items-center"):
                    ui.icon("auto_stories", size="26px").classes("brand-mark")
                    ui.label("长期记忆").classes("brand-name")
                ui.label("MEMORY WORKSPACE").classes("nav-caption")
                for key, (label, icon, _) in VIEWS.items():
                    self.nav_buttons[key] = (
                        ui.button(label, icon=icon, on_click=partial(self.switch_view, key))
                        .props("flat no-caps align=left")
                        .classes("nav-item")
                    )
                ui.space()
                with ui.element("div").classes("connection-block"):
                    self.connection = ui.label("正在连接").classes("connection-state")
                    ui.label(self.api.url.rstrip("/")).classes("connection-address")
                    ui.button("重新连接", icon="refresh", on_click=self.reconnect).props(
                        "flat dense no-caps"
                    ).classes("reconnect")
            with ui.element("main").classes("memory-main"):
                with ui.row().classes("workspace-heading items-center justify-between"):
                    with ui.column().classes("gap-1"):
                        self.heading = ui.label("搜索记忆").classes("page-title")
                        self.caption = ui.label("从已归档会话与事实记忆中查找内容").classes("page-caption")
                    with ui.row().classes("gap-2"):
                        ui.button(
                            "新增事实", icon="add", on_click=partial(self.create_record, "fact")
                        ).props("outline no-caps").classes("new-button")
                        ui.button(
                            "新增会话", icon="add", on_click=partial(self.create_record, "conversation")
                        ).props("unelevated no-caps").classes("new-button")
                self.banner = ui.label("").classes("status-banner")
                self.banner.set_visibility(False)
                with ui.element("div").classes("workspace-columns"):
                    with ui.element("section").classes("list-pane"):
                        with ui.row().classes("filter-row items-center"):
                            self.query = (
                                ui.input(placeholder="用一句话查找记忆")
                                .props("outlined dense clearable")
                                .classes("query-input")
                            )
                            self.query.on("keydown.enter", self.refresh)
                            self.search_button = (
                                ui.button(icon="search", on_click=self.refresh)
                                .props('flat round aria-label="查询"')
                                .tooltip("查询")
                            )
                        with ui.row().classes("search-options items-center") as self.search_options:
                            self.top_k = (
                                ui.number("记忆数", value=5, min=1, max=20, precision=0)
                                .props("outlined dense")
                                .classes("limit-input")
                            )
                            self.message_top_k = (
                                ui.number("代表消息数", value=3, min=1, precision=0)
                                .props("outlined dense")
                                .classes("limit-input")
                            )
                            self.search_kind = (
                                ui.select(
                                    {"all": "全部类型", "conversation": "会话", "fact": "事实"},
                                    value="all",
                                    label="类型",
                                )
                                .props("outlined dense")
                                .classes("limit-input")
                            )
                        with ui.row().classes("list-meta items-center justify-between"):
                            self.list_label = ui.label("最近更新")
                            self.list_count = ui.label("")
                        self.results = ui.column().classes("result-list gap-0")
                        with ui.row().classes("pagination items-center justify-between") as self.pagination:
                            self.previous = ui.button("上一页", on_click=partial(self.change_page, -1)).props(
                                "flat dense no-caps"
                            )
                            self.page_label = ui.label("第 1 页")
                            self.next = ui.button("下一页", on_click=partial(self.change_page, 1)).props(
                                "flat dense no-caps"
                            )
                    self.inspector = ui.column().classes("detail-pane gap-0")
        self.show_empty_detail()
        self.poller = ui.timer(2, self.refresh_status, active=False)
        ui.context.client.on_delete(self.close)
        ui.timer(0.05, self.initialize, once=True)
        self.update_navigation()

    async def close(self) -> None:
        self.poller.deactivate()
        await self.api.close()

    async def initialize(self) -> None:
        await self.refresh_status()
        await self.refresh()
        if self.initial_record:
            await self.open_record({"id": self.initial_record})

    async def reconnect(self) -> None:
        await self.refresh_status()
        await self.refresh()

    async def refresh_status(self) -> None:
        if self.status_busy:
            return
        self.status_busy = True
        try:
            status = await self.api.status()
            self.connection.set_text("已连接 · " + str(status.get("record_count", 0)) + " 条记忆")
            waiting = bool(status.get("waiting_for_index", False))
            self.poller.active = waiting
            self.banner.set_visibility(not status.get("search_available", True))
            self.banner.set_text(
                "索引正在更新，详情仍可查看。" if waiting else "检索暂不可用，请检查后端索引状态。"
            )
        except ApiError as error:
            self.connection.set_text("连接中断")
            self.banner.set_text(str(error))
            self.banner.set_visibility(True)
            self.poller.deactivate()
        finally:
            self.status_busy = False

    def update_navigation(self) -> None:
        for key, button in self.nav_buttons.items():
            button.classes(
                add="nav-active" if key == self.view else "", remove="nav-active" if key != self.view else ""
            )
        labels = {
            "search": ("搜索记忆", "从已归档会话与事实记忆中查找内容"),
            "conversations": ("会话", "查看原始消息与会话摘要"),
            "facts": ("事实", "查看与动态维护长期事实记忆"),
        }
        title, caption = labels[self.view]
        self.heading.set_text(title)
        self.caption.set_text(caption)
        self.query.props(
            "placeholder=" + ("用一句话查找记忆" if self.view == "search" else "筛选标题、摘要或标签")
        )
        self.search_options.set_visibility(self.view == "search")

    async def switch_view(self, view: str) -> None:
        self.view = view
        self.page = 1
        self.query.set_value("")
        self.selected = None
        self.detail_generation += 1
        self.show_empty_detail()
        self.update_navigation()
        await self.refresh()

    async def change_page(self, delta: int) -> None:
        self.page = max(1, self.page + delta)
        await self.refresh(reset_page=False)

    async def refresh(self, reset_page: bool = True) -> None:
        if reset_page:
            self.page = 1
        self.load_generation += 1
        generation = self.load_generation
        self.search_button.disable()
        self.list_label.set_text("读取中…")
        try:
            query = (self.query.value or "").strip()
            semantic = self.view == "search" and bool(query)
            if semantic:
                search_payload: dict[str, Any] = {
                    "query": query,
                    "top_k": int(self.top_k.value or 5),
                    "message_top_k": int(self.message_top_k.value or 3),
                }
                if self.search_kind.value != "all":
                    search_payload["kind"] = self.search_kind.value
                response = await self.api.call("search", search_payload)
                if response.get("search_available") is False:
                    raise ApiError(response.get("message", "索引正在更新，检索暂不可用。"))
                items, total = response["results"], len(response["results"])
            else:
                kind = VIEWS[self.view][2]
                response = await self.api.listing(kind=kind, keyword=query, page=self.page, page_size=20)
                items, total = response["items"], response["total"]
            if generation != self.load_generation:
                return
            self.list_label.set_text("搜索结果" if semantic else "最近更新")
            self.list_count.set_text(f"{total} 条")
            self.pagination.set_visibility(not semantic)
            self.previous.set_enabled(self.page > 1)
            self.next.set_enabled(self.page * 20 < total)
            self.page_label.set_text(f"第 {self.page} 页")
            self.draw_results(items)
        except (ApiError, ValueError) as error:
            if generation == self.load_generation:
                self.list_label.set_text("读取未完成")
                self.results.clear()
                with self.results:
                    ui.label(str(error)).classes("empty-copy")
        finally:
            if generation == self.load_generation:
                self.search_button.enable()

    def draw_results(self, items: list[dict[str, Any]]) -> None:
        self.results.clear()
        with self.results:
            if not items:
                with ui.column().classes("empty-state"):
                    ui.icon("search_off", size="28px")
                    ui.label("没有找到匹配记忆")
                    ui.label("调整查询条件，或新增一条记忆。").classes("empty-copy")
            for item in items:
                with (
                    ui.button(on_click=partial(self.open_record, item))
                    .props("flat no-caps align=left")
                    .classes("result-item"),
                    ui.column().classes("w-full gap-2"),
                ):
                    with ui.row().classes("w-full items-center justify-between gap-2"):
                        ui.label(KINDS.get(item["memory_kind"], item["memory_kind"])).classes("kind-label")
                        if "score" in item:
                            ui.label(f"相似度 {item['score']:.3f}").classes("result-time")
                        else:
                            ui.label(str(item.get("updated_at", "")).replace("T", " ")[:16]).classes(
                                "result-time"
                            )
                    ui.label(item.get("title") or item["id"]).classes("result-title")
                    ui.label(item.get("short_summary") or "").classes("result-summary")
                    tags = item.get("tags", [])
                    if tags:
                        ui.label(" · ".join(tags[:4])).classes("result-tags")

    def show_empty_detail(self) -> None:
        self.inspector.clear()
        with self.inspector, ui.column().classes("detail-placeholder"):
            ui.icon("article", size="36px")
            ui.label("选择一条记忆").classes("placeholder-title")
            ui.label("在这里查看会话原文、事实内容与摘要详情。").classes("empty-copy")

    async def open_record(self, item: dict[str, Any], full: bool = False) -> None:
        self.detail_generation += 1
        generation = self.detail_generation
        self.inspector.classes(add="detail-loading")
        self.inspector.props("aria-busy=true")
        try:
            response = await self.api.detail(
                str(item["id"]), full=full, message_ids=item.get("matched_message_ids")
            )
            if generation != self.detail_generation:
                return
            self.selected = item
            self.detail = response["record"]
            self.message_page = 0
            self.draw_detail()
        except ApiError as error:
            ui.notify(str(error), type="negative")
        finally:
            if generation == self.detail_generation:
                self.inspector.classes(remove="detail-loading")
                self.inspector.props("aria-busy=false")

    def draw_detail(self) -> None:
        self.inspector.clear()
        record = self.detail
        if record is None:
            return
        with self.inspector:
            with ui.row().classes("detail-topline w-full items-center justify-between"):
                ui.label(KINDS[record["memory_kind"]]).classes("kind-label")
                with ui.row().classes("gap-1"):
                    ui.button("编辑", icon="edit", on_click=self.edit_record).props("flat dense no-caps")
                    ui.button(icon="delete_outline", on_click=self.delete_record).props(
                        'flat round dense aria-label="删除记忆"'
                    ).tooltip("删除记忆")
            ui.label(record["title"]).classes("detail-title")
            ui.label(record["id"]).classes("record-id")
            ui.label("更新于 " + str(record.get("updated_at", "")).replace("T", " ")).classes("detail-time")
            if record.get("tags"):
                ui.label(" · ".join(record["tags"])).classes("detail-tags")
            if record.get("short_summary"):
                ui.label(record["short_summary"]).classes("detail-summary")
            if record["memory_kind"] == "fact":
                ui.label("事实内容").classes("section-label")
                ui.markdown(record.get("content", ""), sanitize=True).classes("record-markdown")
                links = record.get("links") or []
                if links:
                    ui.label("关联记忆").classes("section-label")
                    with ui.row().classes("gap-2 flex-wrap"):
                        for linked_id in links:
                            ui.button(
                                linked_id,
                                icon="link",
                                on_click=partial(self.open_record, {"id": linked_id}),
                            ).props("outline dense no-caps")
            else:
                self.draw_messages(record["raw_dialogue"])
            sources = record.get("source_paths", [])
            if sources or record.get("reference_doc_path"):
                ui.label("来源").classes("section-label")
                for source in sources:
                    ui.label(source).classes("source-path")
                if record.get("reference_doc_path"):
                    ui.label(record["reference_doc_path"]).classes("source-path")

    def draw_messages(self, raw: str | dict[str, Any]) -> None:
        if isinstance(raw, str):
            ui.label("历史会话原文").classes("section-label")
            ui.label(raw).classes("raw-text")
            return
        selected = self.selected
        context = raw.get("context")
        if context:
            with ui.row().classes("context-bar w-full items-center justify-between"):
                ui.label("末尾预览" if context.get("mode") == "tail_preview" else "命中消息上下文")
                if selected is not None:
                    ui.button("查看全文", on_click=partial(self.open_record, selected, True)).props(
                        "flat dense no-caps"
                    )
            if context.get("unresolved_message_ids"):
                ui.label("部分消息定位已失效，请查看全文核实。").classes("status-banner")
        messages = raw.get("messages", [])
        hits = set(selected.get("matched_message_ids", [])) if selected is not None else set()
        start = self.message_page * 40
        for message in messages[start : start + 40]:
            if message.get("type") == "omission":
                ui.label("此处省略部分消息").classes("omission")
                continue
            with ui.column().classes(
                "message-block message-hit" if message.get("message_id") in hits else "message-block"
            ):
                with ui.row().classes("w-full items-center justify-between"):
                    ui.label("用户" if message.get("role") == "user" else "助手").classes("message-role")
                    ui.label(message.get("message_id", "")).classes("message-id")
                if message.get("timestamp"):
                    ui.label(str(message["timestamp"])).classes("message-id")
                ui.markdown(message.get("content", ""), sanitize=True).classes("record-markdown")
        if len(messages) > 40:
            with ui.row().classes("pagination items-center"):
                ui.button("前一段", on_click=partial(self.message_segment, -1)).props(
                    "flat dense no-caps"
                ).set_enabled(self.message_page > 0)
                ui.label(f"{start + 1}–{min(start + 40, len(messages))} / {len(messages)} 条")
                ui.button("后一段", on_click=partial(self.message_segment, 1)).props(
                    "flat dense no-caps"
                ).set_enabled(start + 40 < len(messages))

    def message_segment(self, delta: int) -> None:
        self.message_page += delta
        self.draw_detail()

    async def create_record(self, kind: str = "conversation") -> None:
        if kind == "fact":
            record: dict[str, Any] = {
                "memory_kind": "fact",
                "title": "",
                "short_summary": "",
                "content": "",
                "tags": [],
                "links": [],
                "source_paths": [],
                "reference_doc_path": "",
            }
        else:
            record = {
                "memory_kind": kind,
                "title": "",
                "tags": [],
                "source_paths": [],
                "raw_dialogue": {"schema_version": 1, "messages": [{"role": "user", "content": ""}]},
            }
        Editor(self, record).open()

    async def edit_record(self) -> None:
        if self.detail is None:
            return
        try:
            response = await self.api.detail(str(self.detail["id"]), full=True)
            Editor(self, response["record"], response["record_hash"]).open()
        except ApiError as error:
            ui.notify(str(error), type="negative")

    def delete_record(self) -> None:
        record = self.detail
        if record is None:
            return
        with ui.dialog().props("persistent") as dialog, ui.card().classes("delete-dialog"):
            ui.label("删除记忆").classes("editor-title")
            ui.label(record["title"])
            ui.label(KINDS[record["memory_kind"]] + " · " + record["id"]).classes("record-id")
            ui.label("删除后将同步更新检索索引。").classes("empty-copy")
            error_label = ui.label("").classes("form-error")
            with ui.row().classes("justify-end w-full"):
                cancel = ui.button("取消", on_click=dialog.close).props("flat no-caps")

                async def confirm() -> None:
                    confirm_button.disable()
                    cancel.disable()
                    try:
                        await self.api.request("DELETE", "api/v1/memories/" + quote(record["id"], safe=""))
                        dialog.close()
                        self.selected = self.detail = None
                        self.show_empty_detail()
                        await self.refresh()
                        await self.refresh_status()
                    except ApiError as error:
                        error_label.set_text(str(error))
                    finally:
                        if not confirm_button.is_deleted:
                            confirm_button.enable()
                            cancel.enable()

                confirm_button = (
                    ui.button("确认删除", on_click=confirm)
                    .props("unelevated no-caps")
                    .classes("delete-action")
                )
        dialog.open()


class Editor:
    def __init__(self, workspace: Workspace, record: dict[str, Any], fingerprint: str | None = None) -> None:
        self.workspace = workspace
        self.record = copy.deepcopy(record)
        self.original = copy.deepcopy(record)
        self.fingerprint = fingerprint
        self.kind = str(record["memory_kind"])
        self.controls: dict[str, Any] = {}
        self.message_page = 0

    def open(self) -> None:
        with ui.dialog().props("persistent") as self.dialog, ui.card().classes("editor-dialog"):
            ui.label(("编辑" if self.fingerprint else "新增") + KINDS[self.kind]).classes("editor-title")
            self.controls["title"] = (
                ui.input("标题", value=self.record.get("title", "")).props("outlined").classes("w-full")
            )
            self.text_field("short_summary", "简短摘要")
            if self.kind == "fact":
                self.text_field("content", "事实内容")
            else:
                raw = self.record.get("raw_dialogue")
                if isinstance(raw, dict):
                    ui.label("原始消息").classes("section-label")
                    self.message_list = ui.column().classes("w-full gap-3")
                    self.render_messages()
                    ui.button("添加消息", icon="add", on_click=self.add_message).props("outline no-caps")
                else:
                    ui.label("历史会话原文").classes("section-label")
                    ui.label(raw or "").classes("raw-text")
            self.controls["tags"] = (
                ui.textarea("标签，每行一个", value="\n".join(self.record.get("tags", [])))
                .props("outlined autogrow")
                .classes("w-full")
            )
            if self.kind == "fact":
                self.controls["links"] = (
                    ui.textarea("关联记忆 ID，每行一个", value="\n".join(self.record.get("links", [])))
                    .props("outlined autogrow")
                    .classes("w-full")
                )
            self.controls["source_paths"] = (
                ui.textarea("来源路径，每行一个", value="\n".join(self.record.get("source_paths", [])))
                .props("outlined autogrow")
                .classes("w-full")
            )
            self.controls["reference_doc_path"] = (
                ui.input("参考文档路径", value=self.record.get("reference_doc_path", ""))
                .props("outlined")
                .classes("w-full")
            )
            self.error = ui.label("").classes("form-error")
            self.latest = ui.link(
                "在新标签页查看最新记录", "/?record=" + quote(self.record.get("id", "")), new_tab=True
            )
            self.latest.set_visibility(False)
            with ui.row().classes("editor-actions w-full justify-end"):
                self.cancel = ui.button("取消", on_click=self.dialog.close).props("flat no-caps")
                self.save = ui.button("保存", icon="check", on_click=self.submit).props("unelevated no-caps")
        self.dialog.open()

    def text_field(self, name: str, label: str) -> None:
        self.controls[name] = (
            ui.textarea(label, value=self.record.get(name, "")).props("outlined autogrow").classes("w-full")
        )

    def render_messages(self) -> None:
        messages = self.record["raw_dialogue"]["messages"]
        self.message_page = min(self.message_page, max(0, (len(messages) - 1) // 10))
        self.message_list.clear()
        start = self.message_page * 10
        with self.message_list:
            for index, message in enumerate(messages[start : start + 10], start):
                with ui.column().classes("message-editor w-full"):
                    with ui.row().classes("w-full items-center justify-between"):
                        ui.label(message.get("message_id") or "新消息").classes("message-id")
                        ui.button(icon="delete_outline", on_click=partial(self.remove_message, index)).props(
                            'flat round dense aria-label="删除此消息"'
                        ).tooltip("删除此消息")
                    ui.select(
                        {"user": "用户", "assistant": "助手"}, value=message.get("role", "user"), label="角色"
                    ).bind_value(message, "role").props("outlined dense").classes("w-full")
                    ui.textarea("消息正文", value=message.get("content", "")).bind_value(
                        message, "content"
                    ).props("outlined autogrow").classes("w-full")
                    if message.get("timestamp"):
                        ui.label(str(message["timestamp"])).classes("message-id")
            with ui.row().classes("items-center"):
                ui.button("前一组", on_click=partial(self.move_messages, -1)).props(
                    "flat dense no-caps"
                ).set_enabled(self.message_page > 0)
                ui.label(
                    f"{start + 1 if messages else 0}–{min(start + 10, len(messages))} / {len(messages)} 条"
                )
                ui.button("后一组", on_click=partial(self.move_messages, 1)).props(
                    "flat dense no-caps"
                ).set_enabled(start + 10 < len(messages))

    def move_messages(self, delta: int) -> None:
        self.message_page += delta
        self.render_messages()

    def add_message(self) -> None:
        messages = self.record["raw_dialogue"]["messages"]
        messages.append({"role": "user", "content": ""})
        self.message_page = (len(messages) - 1) // 10
        self.render_messages()

    def remove_message(self, index: int) -> None:
        self.record["raw_dialogue"]["messages"].pop(index)
        self.render_messages()

    async def submit(self) -> None:
        self.save.disable()
        self.cancel.disable()
        self.error.set_text("")
        try:
            values: dict[str, Any] = {name: control.value or "" for name, control in self.controls.items()}
            for name in ("tags", "source_paths", "links"):
                if name in values:
                    values[name] = [line.strip() for line in values[name].splitlines() if line.strip()]
            if self.kind == "conversation" and isinstance(self.record.get("raw_dialogue"), dict):
                values["raw_dialogue"] = copy.deepcopy(self.record["raw_dialogue"])
            if self.fingerprint:
                changes = {key: value for key, value in values.items() if value != self.original.get(key)}
                if not changes:
                    self.dialog.close()
                    return
                result = await self.workspace.api.call(
                    "update",
                    {"id": self.record["id"], "changes": changes, "expected_record_hash": self.fingerprint},
                )
            else:
                result = await self.workspace.api.call(CREATE_TOOLS[self.kind], values)
            self.dialog.close()
            ui.notify("已保存", type="positive")
            await self.workspace.refresh()
            target_id = result.get("id") or self.record.get("id")
            if target_id:
                await self.workspace.open_record({"id": target_id})
            await self.workspace.refresh_status()
        except ApiError as error:
            self.error.set_text(str(error))
            self.latest.set_visibility(error.status == 409)
            if error.details:
                self.error.set_text(str(error) + " " + str(error.details))
        finally:
            if not self.save.is_deleted:
                self.save.enable()
                self.cancel.enable()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "memory-rag-frontend"}


@ui.page("/")
def workspace_page(record: str | None = None) -> None:
    ui.colors(primary="#2859c5")
    Workspace(record).mount()


def start(host: str = "127.0.0.1", port: int = 18762, show: bool = False) -> None:
    ui.run(
        host=host,
        port=port,
        title="长期记忆",
        language="zh-CN",
        reload=False,
        show=show,
        dark=False,
        fastapi_docs=False,
    )
