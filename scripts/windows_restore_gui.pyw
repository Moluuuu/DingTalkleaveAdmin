"""LA本地灾难恢复工具 GUI。

默认仅校验/预览；恢复前必须停止 LA 服务，选择本地 SQLite 目标并确认。
钉盘下载是独立、显式操作，恢复不会联网或合并业务数据。
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import queue
import sys
import threading
import webbrowser
from tkinter import BOTH, END, LEFT, RIGHT, X, Y, StringVar, Tk, filedialog, messagebox
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from leaveadmin import dingpan_backup
from leaveadmin import windows_restore_leave_balance as restore_core

APP_TITLE = "LA本地灾难恢复工具"
BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"
REPORT_DIR = BASE_DIR / "reports"
WORK_DIR = BASE_DIR / "restore_work"
DOWNLOAD_DIR = BASE_DIR / "downloads"
SETTINGS_FILE = BASE_DIR / "restore_gui_settings.json"


class RestoreGui:
    def __init__(self, root: Tk):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1120x800")
        self.queue: queue.Queue = queue.Queue()
        self.running = False
        self.last_report = None
        self.source_type = StringVar(value="backup")
        self.backup_path = StringVar()
        self.db_path = StringVar()
        # 目标不从设置中自动加载，避免误覆盖上次使用的数据库。
        self.target_path = StringVar()
        self.config_path = StringVar()
        self.dingpan_config_path = StringVar(value=str(BASE_DIR / "dingpan_backup_config.json"))
        self.status_text = StringVar(value="请选择备份包和 LA 本地目标路径，再校验/预览。")
        self._load_settings()
        self._build_ui()
        self.root.after(120, self._poll_queue)

    def _load_settings(self):
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for key in ("backup_path", "db_path", "config_path", "dingpan_config_path"):
            if key in data:
                getattr(self, key).set(data[key])

    def _save_settings(self):
        data = {
            key: getattr(self, key).get()
            for key in ("backup_path", "db_path", "config_path", "dingpan_config_path")
        }
        SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _path_row(self, parent, label, variable, command):
        row = ttk.Frame(parent)
        row.pack(fill=X, pady=4)
        ttk.Label(row, text=label, width=14).pack(side=LEFT)
        ttk.Entry(row, textvariable=variable).pack(side=LEFT, fill=X, expand=True)
        ttk.Button(row, text="选择", command=command).pack(side=RIGHT, padx=(6, 0))

    def _build_ui(self):
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill=BOTH, expand=True)
        ttk.Label(outer, text=APP_TITLE, font=("Microsoft YaHei UI", 18, "bold")).pack(anchor="w")
        ttk.Label(outer, text="默认仅校验/预览，不写库。实际恢复前必须停止 LA 服务及所有数据库访问者。", foreground="#b91c1c").pack(anchor="w", pady=6)
        main = ttk.PanedWindow(outer, orient="horizontal")
        main.pack(fill=BOTH, expand=True)
        left = ttk.Frame(main, padding=8)
        right = ttk.Frame(main, padding=8)
        main.add(left, weight=1)
        main.add(right, weight=2)

        source = ttk.LabelFrame(left, text="1. 本地恢复来源", padding=8)
        source.pack(fill=X)
        ttk.Radiobutton(source, text="已下载的 .tar.gz 备份包", variable=self.source_type, value="backup").pack(anchor="w")
        self._path_row(source, "备份包", self.backup_path, self._choose_backup)
        ttk.Radiobutton(source, text="本地 SQLite 快照", variable=self.source_type, value="db").pack(anchor="w")
        self._path_row(source, "源数据库", self.db_path, self._choose_db)

        download = ttk.LabelFrame(left, text="可选：从钉盘下载最新备份（联网）", padding=8)
        download.pack(fill=X, pady=8)
        self._path_row(download, "下载应用配置", self.config_path, self._choose_config)
        self._path_row(download, "钉盘配置", self.dingpan_config_path, self._choose_dingpan_config)
        ttk.Button(download, text="下载并校验最新钉盘备份", command=self._download_latest_backup_only).pack(fill=X, pady=4)
        ttk.Label(download, text="仅此按钮访问钉盘；不会自动恢复。离线使用可跳过。", wraplength=350).pack(anchor="w")

        target = ttk.LabelFrame(left, text="2. 显式选择 LA 本地 SQLite 目标", padding=8)
        target.pack(fill=X)
        self._path_row(target, "目标数据库", self.target_path, self._choose_target)
        ttk.Label(target, text="完整替换快照，不合并数据；已有目标先备份再原子替换。\n恢复点之后的离职、审批及余额变化必须恢复后对账。", foreground="#b91c1c", wraplength=350).pack(anchor="w", pady=6)
        actions = ttk.Frame(left)
        actions.pack(fill=X, pady=12)
        ttk.Button(actions, text="校验/预览（不写库）", command=lambda: self._run(False)).pack(fill=X, pady=4)
        ttk.Button(actions, text="恢复到本地 SQLite…", command=lambda: self._run(True)).pack(fill=X, pady=4)
        ttk.Button(left, text="导出上次报告 JSON", command=self._export_preview).pack(fill=X)
        ttk.Button(left, text="打开日志目录", command=lambda: self._open_path(LOG_DIR)).pack(fill=X, pady=6)

        summary = ttk.LabelFrame(right, text="恢复摘要 / 备份 manifest", padding=8)
        summary.pack(fill=BOTH, expand=True)
        self.summary_text = ScrolledText(summary, height=15, wrap="word")
        self.summary_text.pack(fill=BOTH, expand=True)
        table_box = ttk.LabelFrame(right, text="完整快照中的必要表（保留其他所有结构和数据）", padding=8)
        table_box.pack(fill=X, pady=8)
        self.tree = ttk.Treeview(table_box, columns=("table", "rows"), show="headings", height=3)
        self.tree.heading("table", text="表")
        self.tree.heading("rows", text="行数")
        self.tree.pack(fill=X)
        log_box = ttk.LabelFrame(outer, text="执行日志", padding=8)
        log_box.pack(fill=X, pady=8)
        self.log_text = ScrolledText(log_box, height=6, wrap="word")
        self.log_text.pack(fill=X)
        ttk.Label(outer, textvariable=self.status_text).pack(fill=X)

    def _choose_backup(self):
        path = filedialog.askopenfilename(title="选择备份包", filetypes=[("Backup package", "*.tar.gz"), ("All files", "*.*")])
        if path:
            self.backup_path.set(path)
            self.source_type.set("backup")

    def _choose_db(self):
        path = filedialog.askopenfilename(title="选择本地 SQLite 快照", filetypes=[("SQLite DB", "*.db"), ("All files", "*.*")])
        if path:
            self.db_path.set(path)
            self.source_type.set("db")

    def _choose_target(self):
        path = filedialog.asksaveasfilename(title="选择 LA 本地 SQLite 目标（服务必须已停止）", defaultextension=".db", confirmoverwrite=False, filetypes=[("SQLite DB", "*.db"), ("All files", "*.*")])
        if path:
            self.target_path.set(path)

    def _choose_config(self):
        path = filedialog.askopenfilename(title="选择仅用于钉盘下载的 config.json", filetypes=[("JSON", "*.json")])
        if path:
            self.config_path.set(path)

    def _choose_dingpan_config(self):
        path = filedialog.askopenfilename(title="选择 dingpan_backup_config.json", filetypes=[("JSON", "*.json")])
        if path:
            self.dingpan_config_path.set(path)

    def _download_latest_backup_only(self):
        if self.running:
            return
        config, dingpan_config = self.config_path.get(), self.dingpan_config_path.get()
        if not config or not dingpan_config or not Path(config).is_file() or not Path(dingpan_config).is_file():
            messagebox.showerror("不能下载", "请选择有效的下载应用 config.json 和 dingpan_backup_config.json")
            return
        self._save_settings()
        self.running = True
        self.status_text.set("正在从钉盘下载最新备份（不执行恢复）…")
        threading.Thread(target=self._download_latest_backup_worker, args=(config, dingpan_config), daemon=True).start()

    def _download_latest_backup_worker(self, config, dingpan_config):
        try:
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            dp_client, dp_cfg = dingpan_backup.build_client_from_configs(config, dingpan_config)
            space_id = dp_client.ensure_space(dp_cfg["space_name"], union_id=dp_cfg["union_id"])
            downloaded = dp_client.download_latest_backup(space_id, DOWNLOAD_DIR / stamp, name_prefix="leaveAdmin-backup-")
            verification = dingpan_backup.verify_backup_package(downloaded["path"])
            if not verification.get("ok"):
                raise RuntimeError("备份包校验失败")
            self.queue.put(("download_done", str(downloaded["path"]), verification["manifest"]))
        except Exception as exc:
            # 下载客户端的异常可能包含认证响应，不把原文输出到日志。
            self.queue.put(("error", f"钉盘下载失败（{type(exc).__name__}）；请核对下载配置与授权。"))

    def _run(self, execute: bool):
        if self.running:
            return
        source_type = self.source_type.get()
        source = self.backup_path.get() if source_type == "backup" else self.db_path.get()
        target = self.target_path.get()
        if not source or not Path(source).is_file() or not target.strip():
            messagebox.showerror("不能执行", "请选择有效的本地来源和明确的 LA 本地 SQLite 目标路径")
            return
        if execute and not messagebox.askyesno(
            "确认本地快照恢复",
            f"请先停止 LA 服务及所有数据库访问者。\n\n目标：{target}\n\n"
            "这会完整替换本地数据库；已有目标先保存回退备份。\n"
            "恢复点之后的离职和业务变化需恢复后对账。\n\n确认服务已停止，并执行恢复？",
        ):
            return
        self._save_settings()
        self.running = True
        self.status_text.set("本地恢复中…" if execute else "校验/预览中（不写目标库）…")
        threading.Thread(target=self._worker, args=(execute, source_type, source, target), daemon=True).start()

    def _worker(self, execute, source_type, source, target):
        try:
            kwargs = {"execute": execute, "confirm_restore": execute}
            if source_type == "backup":
                report = restore_core.restore_from_backup_file(source, target, work_dir=WORK_DIR, **kwargs)
            else:
                report = restore_core.restore(source, target, **kwargs)
            try:
                REPORT_DIR.mkdir(parents=True, exist_ok=True)
                report_path = REPORT_DIR / f"restore-report-{dt.datetime.now():%Y%m%d-%H%M%S-%f}.json"
                report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError as exc:
                # 数据库操作已完成，不能把报告写入失败误报成恢复失败。
                report["report_error"] = f"报告保存失败（{type(exc).__name__}），请记录回退路径并手工导出。"
                self.queue.put(("done", report, "未保存（见摘要）"))
            else:
                self.queue.put(("done", report, str(report_path)))
        except Exception as exc:
            self.queue.put(("error", f"{type(exc).__name__}: {exc}"))

    def _poll_queue(self):
        try:
            while True:
                item = self.queue.get_nowait()
                self.running = False
                if item[0] == "done":
                    self.last_report = item[1]
                    self._render_report(item[1])
                    self.status_text.set(f"完成。报告：{item[2]}")
                    self._log(self.status_text.get())
                elif item[0] == "download_done":
                    self.backup_path.set(item[1])
                    self.source_type.set("backup")
                    self._save_settings()
                    self.status_text.set("钉盘备份已下载并校验；请选择本地目标后预览。")
                    self.summary_text.delete("1.0", END)
                    self.summary_text.insert(END, "已下载：" + item[1] + "\n\n备份 manifest:\n" + json.dumps(item[2], ensure_ascii=False, indent=2))
                    for row in self.tree.get_children():
                        self.tree.delete(row)
                    self.last_report = None
                    self._log(self.status_text.get())
                elif item[0] == "error":
                    self.status_text.set("操作未完成；请查看日志。")
                    self._log(item[1])
                    messagebox.showerror("操作未完成", item[1])
        except queue.Empty:
            pass
        self.root.after(120, self._poll_queue)

    def _render_report(self, report):
        self.summary_text.delete("1.0", END)
        lines = [
            "模式：" + ("校验/预览（未写目标库）" if report["dry_run"] else "本地快照恢复"),
            f"目标：{report['target_db']}",
            f"已恢复：{report['executed']}",
            f"快照表数量：{report['table_count']}",
            f"回退备份：{report.get('rollback_backup') or '无（预览或新目标）'}",
            "恢复点之后的离职、审批、余额变化需恢复后对账；本工具不自动合并。",
        ]
        if report.get("report_error"):
            lines += [report["report_error"]]
        if report.get("manifest"):
            lines += ["", "备份 manifest:", json.dumps(report["manifest"], ensure_ascii=False, indent=2)]
        self.summary_text.insert(END, "\n".join(lines))
        for row in self.tree.get_children():
            self.tree.delete(row)
        for table, rows in report["row_counts"].items():
            self.tree.insert("", END, values=(table, rows))

    def _export_preview(self):
        if not self.last_report:
            messagebox.showinfo("没有报告", "请先校验/预览。")
            return
        path = filedialog.asksaveasfilename(title="保存报告 JSON", initialfile="restore-preview.json", defaultextension=".json", filetypes=[("JSON", "*.json")])
        if path:
            Path(path).write_text(json.dumps(self.last_report, ensure_ascii=False, indent=2), encoding="utf-8")

    def _log(self, msg):
        line = f"[{dt.datetime.now():%H:%M:%S}] {msg}\n"
        self.log_text.insert(END, line)
        self.log_text.see(END)
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with (LOG_DIR / "local-restore.log").open("a", encoding="utf-8") as log:
                log.write(line)
        except OSError as exc:
            self.log_text.insert(END, f"日志未保存（{type(exc).__name__}）；请记录上方结果。\n")

    def _open_path(self, path: Path):
        path.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(path))
        else:
            webbrowser.open(path.as_uri())


def main():
    root = Tk()
    RestoreGui(root)
    root.mainloop()


if __name__ == "__main__":
    main()
