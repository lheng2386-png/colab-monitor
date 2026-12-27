#!/usr/bin/env python3
"""Non-interactive GUI smoke test for the colab-monitor Tkinter app.

Run with the Tk 9.0 interpreter (the system python's Tk 8.5 crashes):
    python3.12 smoke_test.py

What it does
    * puts this directory first on sys.path and imports ``gui``
    * creates the main window / application (adapts to the class name and
      constructor signature; falls back to ``gui.main()`` with an intercepted
      mainloop if no app class is exposed)
    * ~0.5 s after start, selects the first account row (``--auto-click-row``)
      so the detail panel is populated
    * ~7 s after start (after the read-only status refresh has usually landed;
      observed ~5-7 s for 4 accounts), runs ``screencapture -x <out>``
      (whole screen, non-interactive; no window switching) -- default
      /tmp/smoke_gui.png
    * 12 s after start, destroys the window and exits
    * exit code 0 only if: the window opened, mainloop returned, every
      screenshot was written, and no unhandled Tk-callback or background
      thread exceptions were reported
    * optional ``--diagnose`` prints widget geometry (section heights,
      request vs actual size, mapped state) after the refresh -- helps spot
      layout problems visible in the screenshot

Read-only safety
    This script never invokes the grabber, never calls ``colab new`` and never
    clicks ordinary buttons. The auto-select only touches account rows
    (Treeview / Listbox / ``select_*`` methods); the generic "clickable widget"
    fallback is opt-in (``--allow-widget-fallback``) and refuses widgets whose
    text looks like a start/grab/allocate control. Nothing is printed from
    keychain/token values; status dictionaries are never dumped.

Optional arguments (see --help)
    --auto-click-row N    1-based row to select (default 1; 0 disables)
    --out PATH            screenshot path (default /tmp/smoke_gui.png)
    --screenshot-delay MS screenshot timing (default 7000)
    --extra-shot MS       add another screenshot MS after start (<out>_<MS>ms.png)
    --wait-refresh        take the first screenshot only after gui refresh
                          completes (or --refresh-timeout-ms elapses)
    --refresh-timeout-ms MS  cap for --wait-refresh (default 15000)
    --quit-after MS       close the window after MS (default 12000)
    --crop                capture only the app window region (screencapture -R)
    --allow-widget-fallback   allow generic clickable-row-widget auto-select
    --diagnose            print widget geometry diagnostics after refresh
    --exit-grace SEC      force-exit if non-daemon threads keep the process
                          alive after the window closes (default 2.0; 0 = off)
    --click-delay MS      delay before the auto-select (default 500)
    --click-retries N     retries while the account list is still empty (default 20)
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE in sys.path:
    sys.path.remove(HERE)
sys.path.insert(0, HERE)

SIBLINGS = (
    "gui.py",
    "accounts.py",
    "status.py",
    "config.py",
    "errors.py",
    "grabber.py",
    "gui_config.py",
    "release.py",
)

# App-level selection entry points tried when the UI is not a Treeview/Listbox.
_SELECT_METHOD_NAMES = (
    "select_row",
    "_select_row",
    "select_account",
    "_select_account",
    "select_account_at",
    "_select_account_at",
    "on_row_click",
    "_on_row_click",
    "on_row_select",
    "_on_row_select",
    "on_account_click",
    "_on_account_click",
    "on_account_select",
    "_on_account_select",
    "show_account",
    "_show_account",
    "show_account_detail",
    "_show_account_detail",
    "show_detail",
    "_show_detail",
)

# Words that suggest a control would start a GPU grab / create a runtime.
# Used only by the opt-in generic widget fallback.
_DANGER_WORDS = (
    "开始",
    "抢",
    "启动",
    "分配",
    "创建",
    "新建",
    "grab",
    "start",
    "launch",
    "alloc",
    "create",
    "colab new",
)


def log(msg):
    print(msg, flush=True)


def logerr(msg):
    print(msg, file=sys.stderr, flush=True)


def _flush():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass


class SmokeState:
    def __init__(self):
        self.started = time.monotonic()
        self.tk_errors = []
        self.thread_errors = []
        self.shots = []  # list[(path, ok, message)]
        self.click_report = "not attempted"
        self.app_class = None
        self.root = None
        self.app = None
        self.geometry = None
        self.closed = False
        self.mainloop_returned = False
        self.refresh_report = "not checked"
        self.diag_notes = []


# --------------------------------------------------------------------------
# exception hooks
# --------------------------------------------------------------------------
def _install_tk_error_hook(root, state):
    def _report(exc, val, tb):
        text = "".join(traceback.format_exception(exc, val, tb))
        state.tk_errors.append(text)
        logerr("[smoke] !! Tk callback exception:\n" + text)

    try:
        root.report_callback_exception = _report
    except Exception:
        logerr("[smoke] warning: could not install report_callback_exception hook")


def _install_thread_hook(state):
    def _hook(args):
        text = "".join(
            traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)
        )
        state.thread_errors.append(text)
        logerr("[smoke] !! unhandled exception in background thread:\n" + text)

    try:
        threading.excepthook = _hook
    except Exception:
        pass


# --------------------------------------------------------------------------
# widget helpers
# --------------------------------------------------------------------------
def _walk(widget):
    """Depth-first walk over all descendant widgets."""
    try:
        children = widget.winfo_children()
    except Exception:
        return
    for child in children:
        yield child
        yield from _walk(child)


def _find_app_classes(gui_mod):
    """Return candidate application classes as [(name, cls), ...], best first."""
    import tkinter as tk

    preferred, secondary = [], []
    seen = set()
    for name in dir(gui_mod):
        if name.startswith("_"):
            continue
        try:
            obj = getattr(gui_mod, name)
        except Exception:
            continue
        if not isinstance(obj, type) or obj in seen:
            continue
        seen.add(obj)
        mod = getattr(obj, "__module__", "") or ""
        if mod == "tkinter" or mod.startswith("tkinter."):
            continue
        lname = name.lower()
        if lname.endswith("app") or "monitorapp" in lname or lname in ("mainwindow",):
            preferred.append((name, obj))
            continue
        try:
            is_tk = issubclass(obj, tk.Misc)
        except Exception:
            is_tk = False
        refresh_attrs = ("refresh", "_refresh", "refresh_data", "reload", "reload_status")
        if is_tk and any(hasattr(obj, a) for a in refresh_attrs):
            secondary.append((name, obj))
        elif any(hasattr(obj, a) for a in refresh_attrs):
            secondary.append((name, obj))
    preferred.sort(key=lambda item: (0 if issubclass(item[1], tk.Misc) else 1))
    return preferred + secondary


# --------------------------------------------------------------------------
# screenshot
# --------------------------------------------------------------------------
def _shot_paths(out, delays):
    base, ext = os.path.splitext(out)
    ext = ext or ".png"
    paths = []
    for i, delay in enumerate(delays):
        paths.append(out if i == 0 else f"{base}_{delay}ms{ext}")
    return paths


def _take_screenshot(root, state, path, delay_ms, crop):
    geo = None
    try:
        root.update_idletasks()
        geo = (
            root.winfo_rootx(),
            root.winfo_rooty(),
            root.winfo_width(),
            root.winfo_height(),
        )
        state.geometry = geo
    except Exception:
        geo = None

    cmd = ["screencapture", "-x"]
    if crop and geo and geo[2] > 1 and geo[3] > 1:
        x, y, w, h = geo
        pad, pad_top = 12, 34
        cmd += [
            "-R",
            f"{max(0, x - pad)},{max(0, y - pad_top)},{w + 2 * pad},{h + pad_top + pad}",
        ]
    cmd.append(path)

    log(f"[smoke] screencapture @{delay_ms}ms: {' '.join(cmd)}")
    try:
        if os.path.exists(path):
            os.remove(path)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except Exception as exc:
        msg = f"{type(exc).__name__}: {exc}"
        state.shots.append((path, False, msg))
        logerr(f"[smoke] !! screenshot FAILED ({path}): {msg}")
        return

    if proc.returncode != 0 or not os.path.exists(path):
        msg = f"rc={proc.returncode} stderr={proc.stderr.strip()!r}"
        state.shots.append((path, False, msg))
        logerr(f"[smoke] !! screenshot FAILED ({path}): {msg}")
        return

    size = os.path.getsize(path)
    ok = size > 0
    msg = f"{size} bytes, window geometry={geo}"
    state.shots.append((path, ok, msg))
    if ok:
        log(f"[smoke] screenshot -> {path} ({size} bytes, window geometry={geo})")
    else:
        logerr(f"[smoke] !! screenshot is empty: {path}")


# --------------------------------------------------------------------------
# auto-select row
# --------------------------------------------------------------------------
def _click_treeview(root, tv, idx):
    items = list(tv.get_children())
    n = len(items)
    if n == 0:
        return False, "ttk.Treeview found but it has 0 rows"
    if idx >= n:
        return False, f"ttk.Treeview has {n} row(s); cannot select row {idx + 1}"
    iid = items[idx]

    # 1) physical click at the row centre (fires tag_bind / widget button
    #    bindings and the built-in row selection handling)
    clicked = False
    try:
        root.update_idletasks()
        bbox = tv.bbox(iid)
    except Exception:
        bbox = None
    if bbox:
        x = bbox[0] + max(2, bbox[2] // 2)
        y = bbox[1] + max(2, bbox[3] // 2)
        try:
            tv.event_generate("<ButtonPress-1>", x=x, y=y)
            tv.event_generate("<ButtonRelease-1>", x=x, y=y)
            clicked = True
        except Exception:
            clicked = False

    # 2) make sure the row is selected and the <<TreeviewSelect>> handler runs
    try:
        if iid not in tv.selection():
            tv.selection_set(iid)
        tv.focus(iid)
        tv.see(iid)
        tv.event_generate("<<TreeviewSelect>>")
        root.update()
    except Exception as exc:
        return clicked, f"ttk.Treeview row {idx + 1} click={clicked}; selection error: {exc!r}"

    sel = list(tv.selection())
    ok = iid in sel
    how = "simulated click + " if clicked else ""
    report = (
        f"ttk.Treeview row {idx + 1}/{n} ({how}selection_set, "
        f"selection now {len(sel)} row(s), <<TreeviewSelect>> sent)"
    )
    return ok, report


def _click_listbox(root, lb, idx):
    size = lb.size()
    if size == 0:
        return False, "tk.Listbox found but it is empty"
    if idx >= size:
        return False, f"tk.Listbox has {size} row(s); cannot select row {idx + 1}"
    lb.selection_clear(0, "end")
    lb.selection_set(idx)
    lb.activate(idx)
    lb.see(idx)
    try:
        root.update_idletasks()
        bbox = lb.bbox(idx)
    except Exception:
        bbox = None
    clicked = False
    if bbox:
        x = bbox[0] + max(2, bbox[2] // 2)
        y = bbox[1] + max(2, bbox[3] // 2)
        try:
            lb.event_generate("<ButtonPress-1>", x=x, y=y)
            lb.event_generate("<ButtonRelease-1>", x=x, y=y)
            clicked = True
        except Exception:
            pass
    try:
        lb.event_generate("<<ListboxSelect>>")
        root.update()
    except Exception as exc:
        return clicked, f"tk.Listbox row {idx + 1} click={clicked}; event error: {exc!r}"
    return True, (
        f"tk.Listbox row {idx + 1}/{size} ({'simulated click + ' if clicked else ''}"
        f"selection_set, <<ListboxSelect>> sent)"
    )


def _click_via_method(app, idx):
    """Try app.select_row(idx) / app._on_account_select(idx) etc."""
    import inspect

    if app is None:
        return None
    errors = []
    for name in _SELECT_METHOD_NAMES:
        fn = getattr(app, name, None)
        if not callable(fn):
            continue
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            continue
        params = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        required = [p for p in params if p.default is inspect.Parameter.empty]
        if len(required) > 1:
            continue
        if len(required) == 0:
            if not params:
                continue
            pname = params[0].name.lower()
            if not any(
                k in pname
                for k in ("row", "idx", "index", "account", "iid", "key", "item", "sel")
            ):
                continue
        else:
            pname = required[0].name.lower()
            if pname in ("event", "e", "evt"):
                continue  # event-handler, not an index-taking selector
        try:
            fn(idx)
        except Exception as exc:
            errors.append(f"app.{name}({idx}) raised {type(exc).__name__}: {exc}")
            continue
        return True, f"called app.{name}({idx})"
    if errors:
        return False, "app selection method(s) failed: " + " | ".join(errors)
    return None


def _clickable_widgets(root):
    """Non-button widgets that have a <Button-1>/<ButtonRelease-1> binding."""
    import tkinter as tk
    from tkinter import ttk

    skip = (
        tk.Button,
        ttk.Button,
        tk.Treeview,
        ttk.Treeview,
        tk.Listbox,
        tk.Scrollbar,
        ttk.Scrollbar,
        tk.Entry,
        ttk.Entry,
        ttk.Combobox,
        tk.Text,
        tk.Menu,
        tk.Menubutton,
        ttk.Menubutton,
        tk.Checkbutton,
        ttk.Checkbutton,
        tk.Radiobutton,
        ttk.Radiobutton,
        tk.Scale,
        ttk.Scale,
        ttk.Spinbox,
        tk.Spinbox,
        tk.Canvas,
        ttk.Notebook,
        ttk.Panedwindow,
        tk.PanedWindow,
        ttk.Progressbar,
        ttk.Separator,
    )
    cands = []
    for w in _walk(root):
        if isinstance(w, skip):
            continue
        try:
            if w.bind("<Button-1>") or w.bind("<ButtonRelease-1>"):
                cands.append(w)
        except Exception:
            continue

    def has_candidate_ancestor(w):
        p = w
        for _ in range(60):
            try:
                p = p.master
            except Exception:
                return False
            if p is None:
                return False
            if p in cands:
                return True
        return False

    cands = [w for w in cands if not has_candidate_ancestor(w)]
    cands.sort(key=lambda w: (w.winfo_rooty(), w.winfo_rootx()))
    return cands


def _widget_texts(w, depth=0):
    texts = []
    if depth > 4:
        return texts
    try:
        t = w.cget("text")
        if t:
            texts.append(str(t))
    except Exception:
        pass
    try:
        for c in w.winfo_children():
            texts.extend(_widget_texts(c, depth + 1))
    except Exception:
        pass
    return texts


def _looks_dangerous(w):
    joined = " ".join(_widget_texts(w)).lower()
    return any(word in joined for word in _DANGER_WORDS)


def _click_widget(root, w):
    try:
        root.update_idletasks()
        if not w.winfo_ismapped():
            return False, f"{w.winfo_class()} widget not mapped"
        width, height = w.winfo_width(), w.winfo_height()
        if width <= 1 or height <= 1:
            return False, f"{w.winfo_class()} widget has no size ({width}x{height})"
        x, y = width // 2, height // 2
        w.event_generate("<ButtonPress-1>", x=x, y=y)
        w.event_generate("<ButtonRelease-1>", x=x, y=y)
        root.update()
    except Exception as exc:
        return False, f"clicking {w.winfo_class()} raised {exc!r}"
    return True, f"synthetic click on {w.winfo_class()} widget within {width}x{height}"


def _attempt_click(root, app, idx, args):
    """Return (status, report); status is 'ok' | 'retry' | 'fail'."""
    import tkinter as tk
    from tkinter import ttk

    # 1) ttk.Treeview (the one with the most rows)
    tvs = [w for w in _walk(root) if isinstance(w, ttk.Treeview)]
    if tvs:
        tv = max(tvs, key=lambda w: len(w.get_children()))
        items = tv.get_children()
        if len(items) == 0:
            return "retry", (
                f"ttk.Treeview present ({len(tvs)} treeview(s)) but still empty "
                "(account data not loaded yet)"
            )
        if idx >= len(items):
            return "fail", (
                f"ttk.Treeview has only {len(items)} row(s); "
                f"--auto-click-row {idx + 1} is out of range"
            )
        ok, report = _click_treeview(root, tv, idx)
        return ("ok" if ok else "fail"), report

    # 2) tk.Listbox
    lbs = [w for w in _walk(root) if isinstance(w, tk.Listbox)]
    if lbs:
        lb = max(lbs, key=lambda w: w.size())
        if lb.size() == 0:
            return "retry", "tk.Listbox present but still empty (account data not loaded yet)"
        if idx >= lb.size():
            return "fail", (
                f"tk.Listbox has only {lb.size()} row(s); --auto-click-row {idx + 1} is out of range"
            )
        ok, report = _click_listbox(root, lb, idx)
        return ("ok" if ok else "fail"), report

    # 3) app-level selection method
    res = _click_via_method(app, idx)
    if res is not None:
        ok, report = res
        return ("ok" if ok else "fail"), report

    # 4) generic clickable row widgets -- opt-in only (could hit an unrelated control)
    if args.allow_widget_fallback:
        cands = _clickable_widgets(root)
        safe = [w for w in cands if not _looks_dangerous(w)]
        if safe:
            if idx >= len(safe):
                return "fail", (
                    f"only {len(safe)} clickable row widget(s) found; row {idx + 1} out of range"
                )
            ok, report = _click_widget(root, safe[idx])
            return ("ok" if ok else "fail"), report
        return "retry", (
            f"no Treeview/Listbox/select method; {len(cands)} clickable widget(s) found, "
            "none passed the safety text filter"
        )

    return "retry", (
        "no selectable account list found yet (no ttk.Treeview / tk.Listbox / "
        "app select_* method); if the UI uses custom row widgets pass "
        "--allow-widget-fallback"
    )


def _auto_click(root, app, state, args, attempt=1):
    if args.auto_click_row <= 0:
        return
    idx = args.auto_click_row - 1
    try:
        root.update_idletasks()
        root.update()
    except Exception:
        pass
    try:
        status, report = _attempt_click(root, app, idx, args)
    except Exception:
        status, report = "fail", "auto-click helper raised:\n" + traceback.format_exc()

    deadline_ms = args._quit_after - 1500
    if status == "retry" and attempt < args.click_retries:
        now_ms = int((time.monotonic() - state.started) * 1000)
        if now_ms < deadline_ms:
            if attempt == 1 or attempt % 4 == 0:
                log(f"[smoke] auto-click attempt {attempt}: {report} (will retry)")
            root.after(
                args.click_retry_ms,
                lambda: _auto_click(root, app, state, args, attempt + 1),
            )
            return

    state.click_report = report
    if status == "ok":
        log(f"[smoke] auto-click OK (attempt {attempt}): {report}")
    elif status == "retry":
        log(f"[smoke] auto-click WARN (gave up after {attempt} attempt(s)): {report}")
    else:
        log(f"[smoke] auto-click FAILED (attempt {attempt}): {report}")


# --------------------------------------------------------------------------
# lifecycle
# --------------------------------------------------------------------------
def _refresh_done(app):
    """Best-effort (read-only) check whether the app's initial refresh landed."""
    if app is None:
        return False
    try:
        if getattr(app, "_refreshing", False):
            return False
        statuses = getattr(app, "statuses", None)
        if statuses is not None:
            accounts = getattr(app, "accounts", None)
            if accounts:
                return len(statuses) >= len(accounts)
            return bool(statuses)
        if getattr(app, "last_refresh", 0):
            return True
    except Exception:
        return False
    return False


def _diagnose(root, app, state):
    """Print read-only geometry diagnostics (never dumps status/token values)."""
    import tkinter as tk

    lines = ["[smoke] --- diagnose (geometry only; no status/token values) ---"]

    def add(msg):
        lines.append("[smoke] " + msg)

    try:
        add(
            f"root: {root.winfo_width()}x{root.winfo_height()} "
            f"(req {root.winfo_reqwidth()}x{root.winfo_reqheight()})"
        )
        add(f"refresh_done={_refresh_done(app)}")
        for panel_attr in ("paned", "detail_paned"):
            paned = getattr(app, panel_attr, None)
            if paned is None:
                continue
            try:
                panes = [root.nametowidget(str(p)) for p in paned.panes()]
            except Exception:
                panes = []
            add(
                f"{panel_attr}: {paned.winfo_width()}x{paned.winfo_height()} "
                f"(req {paned.winfo_reqwidth()}x{paned.winfo_reqheight()}), "
                f"panes={len(panes)}"
            )
            for i, pane in enumerate(panes):
                try:
                    add(
                        f"  pane[{i}] {pane.winfo_class()}: "
                        f"{pane.winfo_width()}x{pane.winfo_height()} "
                        f"(req {pane.winfo_reqwidth()}x{pane.winfo_reqheight()}) "
                        f"mapped={pane.winfo_ismapped()}"
                    )
                except Exception:
                    pass
        # key widgets
        for attr in (
            "tree",
            "detail_paned",
            "cfg_host",
            "cfg_panel",
            "start_btn",
            "stop_btn",
            "release_btn",
            "log_text",
        ):
            w = getattr(app, attr, None)
            if w is None:
                continue
            try:
                add(
                    f"{attr}: {w.winfo_class()} {w.winfo_width()}x{w.winfo_height()} "
                    f"(req {w.winfo_reqwidth()}x{w.winfo_reqheight()}) "
                    f"mapped={w.winfo_ismapped()}"
                )
            except Exception:
                pass
        # cfg panel children (informational)
        cfg_panel = getattr(app, "cfg_panel", None)
        if cfg_panel is not None:
            try:
                kids = cfg_panel.winfo_children()
                vis = []
                for c in kids:
                    try:
                        if c.winfo_ismapped() and c.winfo_height() > 1:
                            vis.append(f"{c.winfo_class()}+{c.winfo_height()}")
                    except Exception:
                        pass
                add(
                    f"cfg_panel children: {len(kids)} total, "
                    f"{len(vis)} mapped with height>1"
                )
                if vis and cfg_panel.winfo_height() <= 40:
                    add(
                        "LAYOUT ISSUE: cfg_panel is clipped "
                        f"({cfg_panel.winfo_height()}px tall, req "
                        f"{cfg_panel.winfo_reqheight()}px)"
                    )
            except Exception:
                pass
        # start/stop button mapped state
        for attr in ("start_btn", "stop_btn", "release_btn"):
            w = getattr(app, attr, None)
            if w is not None:
                try:
                    if not w.winfo_ismapped():
                        add(f"LAYOUT ISSUE: {attr} is not mapped (hidden/collapsed)")
                except Exception:
                    pass
        # tree row count (count only, no values)
        tree = getattr(app, "tree", None)
        if tree is not None:
            try:
                add(f"tree rows: {len(tree.get_children())}")
            except Exception:
                pass
        # detail pane actual height vs requested
        dp = getattr(app, "detail_paned", None)
        if dp is not None:
            try:
                if dp.winfo_height() < dp.winfo_reqheight() - 20:
                    add(
                        f"LAYOUT ISSUE: detail_paned clipped: "
                        f"{dp.winfo_height()}px tall, req {dp.winfo_reqheight()}px "
                        f"(children clipped at bottom)"
                    )
            except Exception:
                pass
    except Exception:
        add("diagnose error: " + traceback.format_exc().replace("\n", " | "))

    for line in lines:
        log(line)
    state.diag_notes = lines


def _shutdown(root, state):
    if state.closed:
        return
    state.closed = True
    log("[smoke] closing window (destroy)")
    try:
        root.destroy()
    except Exception:
        text = traceback.format_exc()
        state.tk_errors.append(text)
        logerr("[smoke] !! destroy raised:\n" + text)


def _arm(root, state, args, app):
    _install_tk_error_hook(root, state)
    delays = args._shot_delays
    quit_after = args._quit_after

    try:
        root.lift()
        root.focus_force()
    except Exception:
        pass

    if args.auto_click_row > 0:
        click_at = max(50, min(args.click_delay, min(delays) - 150))
        if click_at < args.click_delay:
            log(
                f"[smoke] note: auto-click moved to {click_at} ms so it happens "
                f"before the {min(delays)} ms screenshot"
            )
        root.after(click_at, lambda: _auto_click(root, app, state, args, attempt=1))
    else:
        state.click_report = "disabled (--auto-click-row 0)"

    paths = _shot_paths(args.out, delays)
    pending_shots = list(zip(paths, delays))

    def shoot_next():
        if not pending_shots:
            return
        path, delay = pending_shots.pop(0)
        now_ms = int((time.monotonic() - state.started) * 1000)
        _take_screenshot(root, state, path, max(delay, now_ms), args.crop)
        if pending_shots:
            nxt_delay = pending_shots[0][1]
            elapsed = int((time.monotonic() - state.started) * 1000)
            root.after(max(100, nxt_delay - elapsed), shoot_next)

    def schedule_first(delay):
        if args._wait_refresh:
            def wait_tick():
                elapsed = int((time.monotonic() - state.started) * 1000)
                if _refresh_done(app) or elapsed >= args.refresh_timeout_ms:
                    if _refresh_done(app):
                        state.refresh_report = f"completed at ~{elapsed} ms"
                        log(f"[smoke] refresh completed at ~{elapsed} ms")
                    else:
                        state.refresh_report = (
                            f"TIMED OUT after {elapsed} ms (still refreshing or no statuses)"
                        )
                        log(
                            f"[smoke] WARN: refresh not complete after {elapsed} ms "
                            f"(timeout {args.refresh_timeout_ms} ms); screenshotting anyway"
                        )
                    if elapsed < delay:
                        root.after(delay - elapsed, shoot_next)
                    else:
                        shoot_next()
                    return
                root.after(100, wait_tick)
            log(
                f"[smoke] --wait-refresh: first shot after refresh completes "
                f"(timeout {args.refresh_timeout_ms} ms)"
            )
            root.after(50, wait_tick)
        else:
            root.after(delay, shoot_next)

    schedule_first(delays[0])

    if args.diagnose:
        diag_at = max(args._quit_after - 1500, 0)
        root.after(diag_at, lambda: _diagnose(root, app, state))

    root.after(quit_after, lambda: _shutdown(root, state))
    log(
        f"[smoke] scheduled: auto-click row {args.auto_click_row} (0 = off), "
        f"screenshots at {delays} ms -> {paths}, close at {quit_after} ms"
    )


def _summarize(state, args):
    elapsed = time.monotonic() - state.started
    log("")
    log("[smoke] ================= summary =================")
    log(
        f"[smoke] python={sys.executable} app_class={state.app_class or '(via gui.main)'} "
        f"window_geometry={state.geometry} elapsed={elapsed:.1f}s"
    )
    log(
        f"[smoke] window closed: {state.closed}; mainloop returned: {state.mainloop_returned}"
    )
    log(f"[smoke] auto-click: {state.click_report}")
    if args._wait_refresh or state.refresh_report != "not checked":
        log(f"[smoke] refresh wait: {state.refresh_report}")
    shots_ok = bool(state.shots) and all(ok for _, ok, _ in state.shots)
    for path, ok, msg in state.shots:
        log(f"[smoke] screenshot {'OK  ' if ok else 'FAIL'} {path} ({msg})")
    if args.diagnose:
        for line in state.diag_notes:
            log(line)
        if not state.diag_notes:
            log("[smoke] diagnose: no notes recorded (app not present at diagnose time?)")
    if state.tk_errors:
        log(f"[smoke] Tk callback errors: {len(state.tk_errors)}")
    if state.thread_errors:
        log(f"[smoke] background thread errors: {len(state.thread_errors)}")

    ok = (
        shots_ok
        and not state.tk_errors
        and not state.thread_errors
        and state.mainloop_returned
    )
    if ok:
        log("[smoke] RESULT: PASS (exit 0)")
        return 0

    reasons = []
    if not state.shots:
        reasons.append("no screenshot attempted")
    elif not shots_ok:
        reasons.append("screenshot failed")
    if state.tk_errors:
        reasons.append(f"{len(state.tk_errors)} Tk callback error(s)")
    if state.thread_errors:
        reasons.append(f"{len(state.thread_errors)} background thread error(s)")
    if not state.mainloop_returned:
        reasons.append("mainloop never returned")
    log("[smoke] RESULT: FAIL (" + "; ".join(reasons) + ") (exit 1)")
    return 1


def _run_via_gui_main(gui_mod, state, args):
    """Fallback: call gui.main() and hook into mainloop to schedule our actions."""
    import tkinter as tk

    real_mainloop = tk.Misc.mainloop

    def hooked_mainloop(self, n=0):
        if state.root is None:
            state.root = self
            _arm(self, state, args, None)
        try:
            return real_mainloop(self, n)
        finally:
            state.mainloop_returned = True

    tk.Misc.mainloop = hooked_mainloop

    def _module_mainloop(n=0):
        # tkinter.mainloop() goes straight to the Tcl interpreter; route it
        # through our hooked root.mainloop() instead.
        root = tk._default_root
        if root is None:
            raise RuntimeError("tk.mainloop(): no default root window")
        return root.mainloop(n)

    tk.mainloop = _module_mainloop

    try:
        gui_mod.main()
    except SystemExit as exc:
        if exc.code not in (None, 0):
            logerr(f"[smoke] !! gui.main() exited with SystemExit({exc.code!r})")
            _summarize(state, args)
            return 2
    except Exception:
        logerr("[smoke] !! gui.main() raised:\n" + traceback.format_exc())
        _summarize(state, args)
        return 1

    if state.root is None:
        logerr("[smoke] !! gui.main() returned without ever entering mainloop()")
        return 2
    return _summarize(state, args)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Non-interactive GUI smoke test for colab-monitor (read-only, never starts a grab).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  python3.12 smoke_test.py\n"
            "  python3.12 smoke_test.py --auto-click-row 2 --out /tmp/smoke_gui.png\n"
            "  python3.12 smoke_test.py --wait-refresh --diagnose\n"
            "  python3.12 smoke_test.py --screenshot-delay 4000 --extra-shot 8000\n"
        ),
    )
    p.add_argument(
        "--auto-click-row",
        type=int,
        default=1,
        metavar="N",
        help="1-based account row to auto-select so the detail panel is shown (default: 1; 0 disables)",
    )
    p.add_argument(
        "--out",
        default="/tmp/smoke_gui.png",
        help="screenshot path (default: /tmp/smoke_gui.png)",
    )
    p.add_argument(
        "--screenshot-delay",
        type=int,
        default=7000,
        metavar="MS",
        help="ms after startup before the (first) screenshot (default: 7000; the read-only "
        "status refresh for 4 accounts was observed to take ~5-7 s)",
    )
    p.add_argument(
        "--extra-shot",
        type=int,
        action="append",
        default=[],
        metavar="MS",
        help="take another screenshot MS after startup, saved as <out>_<MS>ms.png (repeatable)",
    )
    p.add_argument(
        "--wait-refresh",
        action="store_true",
        help="take the first screenshot only once the app's status refresh has landed "
        "(or --refresh-timeout-ms elapses); extra shots follow as scheduled",
    )
    p.add_argument(
        "--refresh-timeout-ms",
        type=int,
        default=15000,
        metavar="MS",
        help="cap for --wait-refresh (default: 15000)",
    )
    p.add_argument(
        "--diagnose",
        action="store_true",
        help="print widget geometry diagnostics (section heights, request vs actual, "
        "mapped state) shortly before closing; never prints status/token values",
    )
    p.add_argument(
        "--click-delay",
        type=int,
        default=500,
        metavar="MS",
        help="ms after startup before the auto-select (default: 500)",
    )
    p.add_argument(
        "--click-retries",
        type=int,
        default=20,
        metavar="N",
        help="retries while the account list is still empty (default: 20)",
    )
    p.add_argument(
        "--click-retry-ms",
        type=int,
        default=250,
        metavar="MS",
        help="delay between auto-select retries (default: 250)",
    )
    p.add_argument(
        "--quit-after",
        type=int,
        default=12000,
        metavar="MS",
        help="ms after startup before the window is destroyed (default: 12000)",
    )
    p.add_argument(
        "--crop",
        action="store_true",
        help="capture only the app window region (screencapture -R) instead of the whole screen",
    )
    p.add_argument(
        "--allow-widget-fallback",
        action="store_true",
        help="if there is no Treeview/Listbox/select method, synthesise a click on the "
        "N-th clickable non-button widget (text filter refuses start/grab-like controls)",
    )
    p.add_argument(
        "--exit-grace",
        type=float,
        default=2.0,
        metavar="SEC",
        help="force-exit if non-daemon threads keep the process alive after the window "
        "closes (default: 2.0; 0 disables)",
    )
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    state = SmokeState()
    log(f"[smoke] python: {sys.executable} ({sys.version.split()[0]})")

    try:
        import tkinter as tk

        try:
            patch = tk.Tcl().eval("info patchlevel")
        except Exception:
            patch = "?"
        log(f"[smoke] Tk: {tk.TkVersion} (patchlevel {patch})")
    except Exception:
        logerr("[smoke] !! tkinter is unavailable:\n" + traceback.format_exc())
        return 2

    missing = [n for n in SIBLINGS if not os.path.exists(os.path.join(HERE, n))]
    if missing:
        log(
            "[smoke] note: sibling module file(s) not present: "
            + ", ".join(missing)
            + " (may be normal while other agents are still writing them)"
        )

    try:
        import gui
    except Exception:
        logerr("[smoke] !! import gui failed:\n" + traceback.format_exc())
        return 2
    log(f"[smoke] imported gui from {getattr(gui, '__file__', '?')}")

    _install_thread_hook(state)

    delays = sorted(set([args.screenshot_delay] + list(args.extra_shot)))
    quit_after = max(args.quit_after, max(delays) + 500)
    if args.wait_refresh:
        # Give the wait loop room to reach its timeout before the window closes.
        quit_after = max(quit_after, args.refresh_timeout_ms + 1500)
    if quit_after != args.quit_after:
        log(
            f"[smoke] note: --quit-after raised to {quit_after} ms so the last screenshot fits"
        )
    args._shot_delays = delays
    args._quit_after = quit_after
    args._wait_refresh = bool(args.wait_refresh)

    try:
        candidates = _find_app_classes(gui)
    except Exception:
        logerr("[smoke] !! scanning gui.py for app classes failed:\n" + traceback.format_exc())
        return 2
    log(
        "[smoke] candidate app classes: "
        + (", ".join(name for name, _ in candidates) or "(none)")
    )

    root = None
    app = None
    build_errors = []
    for name, cls in candidates:
        try:
            self_rooted = issubclass(cls, (tk.Tk, tk.Toplevel))
        except Exception:
            self_rooted = False
        if self_rooted:
            try:
                app = cls()
                root = app
            except Exception as exc:
                build_errors.append(
                    f"{name}(): {type(exc).__name__}: {exc}\n{traceback.format_exc()}"
                )
                continue
            state.app_class = name
            log(f"[smoke] instantiated {name}() -> self-rooted Tk window")
            break
        r = tk.Tk()
        try:
            app = cls(r)
        except Exception as exc:
            build_errors.append(
                f"{name}(root): {type(exc).__name__}: {exc}\n{traceback.format_exc()}"
            )
            try:
                r.destroy()
            except Exception:
                pass
            continue
        root = r
        state.app_class = name
        log(f"[smoke] instantiated {name}(root)")
        break

    if root is None:
        for err in build_errors:
            logerr("[smoke] build attempt failed:\n" + err)
        main_fn = getattr(gui, "main", None)
        if callable(main_fn):
            log("[smoke] falling back to gui.main() with an intercepted mainloop")
            return _finish(state, args, _run_via_gui_main(gui, state, args))
        logerr(
            "[smoke] !! no usable application class or gui.main() found in gui.py "
            "(looked for a class named *App / a class with refresh() methods)"
        )
        return 2

    state.root = root
    state.app = app
    _arm(root, state, args, app)

    try:
        root.mainloop()
    except Exception:
        text = traceback.format_exc()
        state.tk_errors.append(text)
        logerr("[smoke] !! mainloop raised:\n" + text)
    state.mainloop_returned = True
    return _finish(state, args, _summarize(state, args))


def _finish(state, args, code):
    """Print final status, arm a force-exit watchdog for stuck threads, return code."""
    if code == 0:
        log("[smoke] done: OK")
    else:
        logerr(f"[smoke] done: exit code {code}")
    _flush()
    grace = args.exit_grace
    if grace and grace > 0:
        def _force():
            logerr(
                f"[smoke] !! interpreter still alive {grace:.1f}s after shutdown "
                f"(non-daemon thread still running?); forcing exit with code {code}"
            )
            _flush()
            os._exit(code)

        timer = threading.Timer(grace, _force)
        timer.daemon = True
        timer.start()
    return code


if __name__ == "__main__":
    sys.exit(main())
