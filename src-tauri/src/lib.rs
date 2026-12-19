//! JET Brick 4 — Tauri 2 shell.
//!
//! Behaviour (docs/BRICK4-TAURI.md has the full picture):
//! * Starts (or adopts an already-running) Python FastAPI sidecar on
//!   127.0.0.1:8765, waits for `GET /health`, then points the window at the
//!   existing orb UI served by the backend — `static/` is reused as-is,
//!   with `static/tauri-bridge.js` as the only JS addition.
//! * Boot: full orb window for the startup greeting, then shrinks to a
//!   draggable, always-on-top, transparent, frameless mini-orb at the
//!   bottom-right (position remembered in app data).
//! * Wake phrase / click / Ctrl+Alt+J / tray expand it again; wake-expanded
//!   windows shrink back once JET is idle and the conversation window ends.
//! * Tray: Open, Mute Mic, Settings, Diagnostics, Start with Windows, Quit.
//! * Single instance; autostart via plugin (replaces the .bat shortcut);
//!   sidecar restart max 3 with backoff; clean process-tree shutdown.
//!
//! Keys stay in the checkout's `.env`, read only by Python. The shell never
//! reads, stores, or forwards them.

mod backend;
mod sidecar;
mod window_state;

use std::path::PathBuf;
use std::process::Child;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tauri::menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{
    AppHandle, Emitter, LogicalPosition, LogicalSize, Manager, RunEvent, WebviewWindow,
    WindowEvent, Wry,
};
use tauri_plugin_autostart::{MacosLauncher, ManagerExt};
use tauri_plugin_global_shortcut::{Code, GlobalShortcutExt, Modifiers, Shortcut, ShortcutState};

use backend::HandsFreeStatus;
use window_state::{ExpandedGeom, MiniPos, WindowState, MINI_HEIGHT, MINI_WIDTH};

const WINDOW_LABEL: &str = "main";
const TRAY_ID: &str = "jet-tray";
/// How often the monitor thread polls `/health` (loopback, tiny payload).
const POLL_INTERVAL: Duration = Duration::from_millis(700);
/// Show the window even if the backend never becomes healthy, so sir sees
/// JET (and can Quit from the tray) instead of nothing.
const SHOW_ANYWAY_AFTER: Duration = Duration::from_secs(25);
/// Boot orb stays up at least this long before auto-shrinking.
const BOOT_MIN_EXPANDED: Duration = Duration::from_secs(3);
/// Absolute boot auto-shrink deadline if greeting signals never arrive.
const BOOT_MAX_EXPANDED: Duration = Duration::from_secs(75);
/// Wake-expanded window shrinks after this long idle (covers the backend's
/// 20 s conversation window plus grace).
const WAKE_IDLE_SHRINK_AFTER: Duration = Duration::from_secs(25);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Mode {
    Expanded,
    Mini,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ExpandReason {
    /// Boot greeting — auto-shrink when the greeting is done.
    Boot,
    /// Wake phrase / active command — auto-shrink when idle again.
    Wake,
    /// Tray / hotkey / click / settings — stays until sir shrinks it.
    Manual,
}

struct BackendInner {
    child: Option<Child>,
    /// True when the backend was already running (e.g. run_jet.bat) and the
    /// shell must not kill it on quit.
    adopted: bool,
    restarts: u32,
    restart_due: Option<Instant>,
    gave_up: bool,
    healthy: bool,
    healthy_since: Option<Instant>,
    consecutive_failures: u32,
    navigated: bool,
    status: Option<HandsFreeStatus>,
}

struct Inner {
    mode: Mode,
    reason: ExpandReason,
    orb_state: String,
    last_activity: Instant,
    interacted: bool,
    greeting_done: bool,
    quitting: bool,
    pending_ui_action: Option<String>,
    window_state: WindowState,
    data_dir: Option<PathBuf>,
    project_root: Option<PathBuf>,
    backend: BackendInner,
    mute_item: Option<CheckMenuItem<Wry>>,
    autostart_item: Option<CheckMenuItem<Wry>>,
    last_geometry_save: Instant,
    started_at: Instant,
    shown_at: Option<Instant>,
}

pub struct AppState {
    inner: Mutex<Inner>,
}

impl AppState {
    fn new() -> Self {
        let now = Instant::now();
        Self {
            inner: Mutex::new(Inner {
                mode: Mode::Expanded,
                reason: ExpandReason::Boot,
                orb_state: "idle".to_string(),
                last_activity: now,
                interacted: false,
                greeting_done: false,
                quitting: false,
                pending_ui_action: None,
                window_state: WindowState::default(),
                data_dir: None,
                project_root: None,
                backend: BackendInner {
                    child: None,
                    adopted: false,
                    restarts: 0,
                    restart_due: None,
                    gave_up: false,
                    healthy: false,
                    healthy_since: None,
                    consecutive_failures: 0,
                    navigated: false,
                    status: None,
                },
                mute_item: None,
                autostart_item: None,
                last_geometry_save: now,
                started_at: now,
                shown_at: None,
            }),
        }
    }

    fn lock(&self) -> MutexGuard<'_, Inner> {
        // Never panic the shell over a poisoned lock; state is best-effort.
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }
}

fn state_of(app: &AppHandle) -> Arc<AppState> {
    app.state::<Arc<AppState>>().inner().clone()
}

fn main_window(app: &AppHandle) -> Option<WebviewWindow> {
    app.get_webview_window(WINDOW_LABEL)
}

fn log_line(app: &AppHandle, msg: &str) {
    eprintln!("[JET shell] {msg}");
    let data_dir = state_of(app).lock().data_dir.clone();
    if let Some(dir) = data_dir {
        let path = dir.join("logs").join("shell.log");
        if let Some(parent) = path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        use std::io::Write;
        if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(path) {
            let _ = writeln!(f, "[JET shell] {msg}");
        }
    }
}

// ---------------------------------------------------------------------------
// Window geometry helpers
// ---------------------------------------------------------------------------

/// Primary monitor as logical `(x, y, width, height)`.
fn monitor_logical(window: &WebviewWindow) -> (f64, f64, f64, f64) {
    let monitor = window
        .current_monitor()
        .ok()
        .flatten()
        .or_else(|| window.primary_monitor().ok().flatten());
    match monitor {
        Some(m) => {
            let scale = m.scale_factor();
            let pos = m.position().to_logical::<f64>(scale);
            let size = m.size().to_logical::<f64>(scale);
            (pos.x, pos.y, size.width, size.height)
        }
        None => (0.0, 0.0, 1920.0, 1080.0),
    }
}

/// Read the window's current logical position/size into saved state.
fn capture_geometry(app: &AppHandle, window: &WebviewWindow) {
    let Ok(scale) = window.scale_factor() else { return };
    let Ok(pos) = window.outer_position() else { return };
    let Ok(size) = window.outer_size() else { return };
    let pos = pos.to_logical::<f64>(scale);
    let size = size.to_logical::<f64>(scale);

    let st = state_of(app);
    let mut inner = st.lock();
    match inner.mode {
        Mode::Mini => {
            inner.window_state.mini = Some(MiniPos { x: pos.x, y: pos.y });
        }
        Mode::Expanded => {
            // Ignore transient tiny sizes while shrinking.
            if size.width >= 600.0 && size.height >= 400.0 {
                inner.window_state.expanded = Some(ExpandedGeom {
                    x: pos.x,
                    y: pos.y,
                    width: size.width,
                    height: size.height,
                });
            }
        }
    }
    if let Some(dir) = inner.data_dir.clone() {
        let snapshot = inner.window_state.clone();
        drop(inner);
        snapshot.save(&window_state::state_file_path(&dir));
    }
}

fn emit_mode(app: &AppHandle, mode: Mode) {
    let _ = app.emit(
        "jet://mode",
        json!({ "mode": if mode == Mode::Mini { "mini" } else { "expanded" } }),
    );
}

fn emit_backend_status(app: &AppHandle) {
    let payload = {
        let inner = state_of(app).lock();
        let st = inner.backend.status.clone();
        json!({
            "healthy": inner.backend.healthy,
            "gave_up": inner.backend.gave_up,
            "mode": st.as_ref().map(|s| s.mode.clone()).unwrap_or_else(|| "disabled".to_string()),
            "muted": st.as_ref().map(|s| s.muted).unwrap_or(false),
            "quiet_paused": st.as_ref().map(|s| s.quiet_paused).unwrap_or(false),
        })
    };
    let _ = app.emit("jet://backend-status", payload);
}

fn update_tray(app: &AppHandle) {
    let (tooltip, muted) = {
        let inner = state_of(app).lock();
        let st = &inner.backend.status;
        let tooltip = if inner.backend.gave_up {
            "JET — backend failed to start, sir (see logs)".to_string()
        } else if !inner.backend.healthy {
            "JET — starting backend…".to_string()
        } else if st.as_ref().map(|s| s.muted).unwrap_or(false) {
            "JET — mic muted".to_string()
        } else if st.as_ref().map(|s| s.quiet_paused).unwrap_or(false) {
            "JET — quiet hours (listening paused)".to_string()
        } else if st.as_ref().map(|s| s.is_active()).unwrap_or(false) {
            "JET — listening…".to_string()
        } else {
            "JET — listening for wake phrase (Ctrl+Alt+J)".to_string()
        };
        (tooltip, st.as_ref().map(|s| s.muted).unwrap_or(false))
    };
    if let Some(tray) = app.tray_by_id(TRAY_ID) {
        let _ = tray.set_tooltip(Some(tooltip.as_str()));
    }
    let mute_item = state_of(app).lock().mute_item.clone();
    if let Some(item) = mute_item {
        let _ = item.set_checked(muted);
    }
}

// ---------------------------------------------------------------------------
// Expand / collapse
// ---------------------------------------------------------------------------

fn expand_window(app: &AppHandle, reason: ExpandReason) {
    let Some(window) = main_window(app) else { return };
    {
        let st = state_of(app);
        let mut inner = st.lock();
        if inner.mode == Mode::Expanded {
            // Already up: a manual open still promotes it so it will not
            // auto-shrink from under sir.
            if reason == ExpandReason::Manual {
                inner.reason = ExpandReason::Manual;
            }
            inner.last_activity = Instant::now();
            drop(inner);
            let _ = window.show();
            let _ = window.set_focus();
            return;
        }
        inner.mode = Mode::Expanded;
        inner.reason = reason;
        inner.last_activity = Instant::now();
    }

    let saved = state_of(app).lock().window_state.expanded;
    let monitor = monitor_logical(&window);
    let _ = window.set_skip_taskbar(false);
    let _ = window.set_always_on_top(false);
    let _ = window.set_resizable(true);
    let _ = window.set_shadow(true);
    match saved {
        Some(g) => {
            let (x, y) = window_state::clamp_to_monitor((g.x, g.y), (g.width, g.height), monitor);
            let _ = window.set_size(LogicalSize::new(g.width, g.height));
            let _ = window.set_position(LogicalPosition::new(x, y));
        }
        None => {
            let _ = window.set_size(LogicalSize::new(
                window_state::EXPANDED_WIDTH,
                window_state::EXPANDED_HEIGHT,
            ));
            let _ = window.center();
        }
    }
    let _ = window.show();
    let _ = window.set_focus();
    emit_mode(app, Mode::Expanded);
    update_tray(app);
}

fn collapse_window(app: &AppHandle) {
    let Some(window) = main_window(app) else { return };
    // Save expanded geometry before flipping mode.
    capture_geometry(app, &window);
    {
        let st = state_of(app);
        let mut inner = st.lock();
        if inner.mode == Mode::Mini {
            return;
        }
        inner.mode = Mode::Mini;
        inner.reason = ExpandReason::Manual;
    }

    let saved = state_of(app).lock().window_state.mini;
    let monitor = monitor_logical(&window);
    let (x, y) = match saved {
        Some(p) => window_state::clamp_to_monitor((p.x, p.y), (MINI_WIDTH, MINI_HEIGHT), monitor),
        None => window_state::bottom_right(monitor, MINI_WIDTH, MINI_HEIGHT),
    };
    let _ = window.set_resizable(false);
    let _ = window.set_shadow(false);
    let _ = window.set_size(LogicalSize::new(MINI_WIDTH, MINI_HEIGHT));
    let _ = window.set_position(LogicalPosition::new(x, y));
    let _ = window.set_always_on_top(true);
    let _ = window.set_skip_taskbar(true);
    let _ = window.show();
    emit_mode(app, Mode::Mini);
    update_tray(app);
    capture_geometry(app, &window);
}

fn toggle_window(app: &AppHandle) {
    let mode = state_of(app).lock().mode;
    match mode {
        Mode::Mini => expand_window(app, ExpandReason::Manual),
        Mode::Expanded => collapse_window(app),
    }
}

/// Expand and ask the bridge to open Settings / Diagnostics. If the page has
/// not loaded yet, the action is queued and handed over on bridge-ready.
fn open_ui_action(app: &AppHandle, action: &str) {
    expand_window(app, ExpandReason::Manual);
    state_of(app).lock().pending_ui_action = Some(action.to_string());
    let _ = app.emit("jet://ui-action", json!({ "action": action }));
}

// ---------------------------------------------------------------------------
// Sidecar lifecycle
// ---------------------------------------------------------------------------

fn spawn_backend(app: &AppHandle) -> bool {
    let (root, data_dir) = {
        let inner = state_of(app).lock();
        (inner.project_root.clone(), inner.data_dir.clone())
    };
    let Some(root) = root else {
        log_line(app, "JET checkout not found; set JET_HOME to the repo folder, sir.");
        return false;
    };
    let log_path = data_dir
        .unwrap_or_else(|| root.clone())
        .join("logs")
        .join("sidecar.log");
    let cmd = sidecar::build_sidecar_command(&root, cfg!(windows), |p| p.is_file());
    log_line(
        app,
        &format!("Starting backend: {:?} {:?} (cwd {:?})", cmd.program, cmd.args, cmd.cwd),
    );
    match sidecar::spawn_sidecar(&cmd, &log_path) {
        Ok(child) => {
            let mut inner = state_of(app).lock();
            inner.backend.child = Some(child);
            inner.backend.adopted = false;
            inner.backend.restart_due = None;
            true
        }
        Err(e) => {
            log_line(app, &format!("Backend spawn failed: {e}"));
            false
        }
    }
}

/// Kill our sidecar's whole process tree (never an adopted backend).
fn shutdown_backend(app: &AppHandle) {
    let child = {
        let mut inner = state_of(app).lock();
        inner.quitting = true;
        if inner.backend.adopted {
            None
        } else {
            inner.backend.child.take()
        }
    };
    if let Some(mut child) = child {
        log_line(app, "Stopping backend process tree…");
        sidecar::kill_process_tree(&mut child);
    }
}

fn quit_app(app: &AppHandle) {
    if let Some(window) = main_window(app) {
        capture_geometry(app, &window);
    }
    shutdown_backend(app);
    app.exit(0);
}

fn toggle_mute(app: &AppHandle) {
    let currently_muted = state_of(app)
        .lock()
        .backend
        .status
        .as_ref()
        .map(|s| s.muted)
        .unwrap_or(false);
    match backend::post_mute(!currently_muted) {
        Some(status) => {
            // Optimistically reflect; the next /health poll confirms.
            let mut inner = state_of(app).lock();
            if let Some(st) = inner.backend.status.as_mut() {
                st.muted = status
                    .get("muted")
                    .and_then(Value::as_bool)
                    .unwrap_or(!currently_muted);
            }
            drop(inner);
            emit_backend_status(app);
            update_tray(app);
        }
        None => {
            log_line(app, "Mute toggle failed: backend unreachable.");
            update_tray(app);
        }
    }
}

// ---------------------------------------------------------------------------
// Monitor thread: health polling, wake-expand, auto-shrink, restarts
// ---------------------------------------------------------------------------

fn monitor_tick(app: &AppHandle) {
    let health = backend::get_health();
    let now = Instant::now();
    let mut actions: Vec<&str> = Vec::new();
    let mut log_messages: Vec<String> = Vec::new();
    let mut status_changed = false;

    {
        let st = state_of(app);
        let mut inner = st.lock();
        if inner.quitting {
            return;
        }

        match &health {
            Some(h) => {
                let status = HandsFreeStatus::from_health(h);
                let prev = inner.backend.status.clone();
                if prev.as_ref() != Some(&status) {
                    status_changed = true;
                }
                // Wake / active command while mini -> expand.
                let was_active = prev.as_ref().map(|s| s.is_active()).unwrap_or(false);
                if status.is_active() && !was_active {
                    inner.last_activity = now;
                    if inner.mode == Mode::Mini {
                        actions.push("expand_wake");
                    }
                }
                if status.is_active() {
                    inner.last_activity = now;
                }
                if status.greeting_settled_without_speech() {
                    inner.greeting_done = true;
                }
                inner.backend.status = Some(status);
                inner.backend.healthy = true;
                inner.backend.consecutive_failures = 0;
                if inner.backend.healthy_since.is_none() {
                    inner.backend.healthy_since = Some(now);
                }
                if let Some(since) = inner.backend.healthy_since {
                    if now.duration_since(since) >= sidecar::HEALTHY_RESET_AFTER {
                        inner.backend.restarts = 0;
                        inner.backend.gave_up = false;
                    }
                }
                if !inner.backend.navigated {
                    actions.push("navigate");
                }
            }
            None => {
                inner.backend.healthy = false;
                inner.backend.healthy_since = None;
                inner.backend.consecutive_failures += 1;
            }
        }

        // Child exit / restart policy (max 3, backoff 1s/2s/4s).
        let child_exited = match inner.backend.child.as_mut() {
            Some(child) => matches!(child.try_wait(), Ok(Some(_))),
            None => false,
        };
        if child_exited {
            inner.backend.child = None;
            log_messages.push("Backend process exited.".to_string());
            schedule_restart(&mut inner, now);
        } else if inner.backend.child.is_none()
            && !inner.backend.adopted
            && !inner.backend.healthy
            && inner.backend.restart_due.is_none()
            && !inner.backend.gave_up
            && inner.project_root.is_some()
            && now.duration_since(inner.started_at) > Duration::from_secs(2)
        {
            // Spawn itself failed earlier (e.g. no Python): same budget.
            schedule_restart(&mut inner, now);
        } else if inner.backend.adopted
            && inner.backend.child.is_none()
            && inner.backend.consecutive_failures >= 5
            && inner.project_root.is_some()
        {
            // The adopted backend (run_jet.bat) went away: take over.
            log_messages.push("Adopted backend stopped answering; starting our own, sir.".to_string());
            inner.backend.adopted = false;
            inner.backend.consecutive_failures = 0;
            schedule_restart(&mut inner, now);
        }
        if let Some(due) = inner.backend.restart_due {
            if now >= due && inner.backend.child.is_none() {
                inner.backend.restart_due = None;
                actions.push("spawn");
            }
        }

        // Show the window even if the backend never came up.
        if !inner.backend.navigated
            && inner.shown_at.is_none()
            && now.duration_since(inner.started_at) >= SHOW_ANYWAY_AFTER
        {
            actions.push("show_anyway");
        }

        // Auto-shrink rules.
        if inner.mode == Mode::Expanded && inner.backend.navigated {
            let shown_for = inner
                .shown_at
                .map(|t| now.duration_since(t))
                .unwrap_or_default();
            let idle_orb = inner.orb_state == "idle";
            match inner.reason {
                ExpandReason::Boot => {
                    let greeting_over = inner.greeting_done && idle_orb;
                    if !inner.interacted
                        && shown_for >= BOOT_MIN_EXPANDED
                        && (greeting_over || shown_for >= BOOT_MAX_EXPANDED)
                    {
                        actions.push("collapse");
                    }
                }
                ExpandReason::Wake => {
                    let hf_idle = inner
                        .backend
                        .status
                        .as_ref()
                        .map(|s| !s.is_active())
                        .unwrap_or(true);
                    if idle_orb
                        && hf_idle
                        && now.duration_since(inner.last_activity) >= WAKE_IDLE_SHRINK_AFTER
                    {
                        actions.push("collapse");
                    }
                }
                ExpandReason::Manual => {}
            }
        }
    }

    for msg in log_messages {
        log_line(app, &msg);
    }
    for action in actions {
        match action {
            "navigate" => {
                if let Some(window) = main_window(app) {
                    if let Ok(url) = sidecar::BACKEND_URL.parse::<tauri::Url>() {
                        let _ = window.navigate(url);
                    }
                    let _ = window.show();
                    let _ = window.set_focus();
                }
                let mut inner = state_of(app).lock();
                inner.backend.navigated = true;
                if inner.shown_at.is_none() {
                    inner.shown_at = Some(Instant::now());
                }
                drop(inner);
                emit_mode(app, Mode::Expanded);
                emit_backend_status(app);
                update_tray(app);
            }
            "show_anyway" => {
                log_line(app, "Backend not healthy yet; showing window anyway, sir.");
                if let Some(window) = main_window(app) {
                    let _ = window.show();
                }
                state_of(app).lock().shown_at = Some(Instant::now());
                update_tray(app);
            }
            "expand_wake" => expand_window(app, ExpandReason::Wake),
            "collapse" => collapse_window(app),
            "spawn" => {
                if !spawn_backend(app) {
                    // Count spawn failure against the same restart budget.
                    let mut inner = state_of(app).lock();
                    schedule_restart(&mut inner, Instant::now());
                    drop(inner);
                    emit_backend_status(app);
                    update_tray(app);
                }
            }
            _ => {}
        }
    }

    if status_changed {
        emit_backend_status(app);
        update_tray(app);
    }
}

fn schedule_restart(inner: &mut Inner, now: Instant) {
    match sidecar::restart_delay(inner.backend.restarts) {
        Some(delay) => {
            inner.backend.restarts += 1;
            inner.backend.restart_due = Some(now + delay);
        }
        None => {
            inner.backend.gave_up = true;
            inner.backend.restart_due = None;
        }
    }
}

fn start_monitor(app: AppHandle) {
    std::thread::spawn(move || loop {
        std::thread::sleep(POLL_INTERVAL);
        if state_of(&app).lock().quitting {
            break;
        }
        // One bad tick must never kill backend supervision.
        let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| monitor_tick(&app)));
    });
}

// ---------------------------------------------------------------------------
// JS bridge commands (static/tauri-bridge.js)
// ---------------------------------------------------------------------------

#[tauri::command]
fn jet_bridge_ready(app: AppHandle) -> Value {
    let mut inner = state_of(&app).lock();
    let pending = inner.pending_ui_action.take();
    let st = inner.backend.status.clone();
    json!({
        "mode": if inner.mode == Mode::Mini { "mini" } else { "expanded" },
        "healthy": inner.backend.healthy,
        "muted": st.as_ref().map(|s| s.muted).unwrap_or(false),
        "quiet_paused": st.as_ref().map(|s| s.quiet_paused).unwrap_or(false),
        "pending_action": pending,
    })
}

#[tauri::command]
fn jet_ui_action_done(app: AppHandle) {
    state_of(&app).lock().pending_ui_action = None;
}

#[tauri::command]
fn jet_expand(app: AppHandle) {
    expand_window(&app, ExpandReason::Manual);
}

#[tauri::command]
fn jet_collapse(app: AppHandle) {
    collapse_window(&app);
}

#[tauri::command]
fn jet_toggle(app: AppHandle) {
    toggle_window(&app);
}

#[tauri::command]
fn jet_orb_state(app: AppHandle, state: String) {
    let mut inner = state_of(&app).lock();
    if state != "idle" {
        inner.last_activity = Instant::now();
    }
    inner.orb_state = state;
}

#[tauri::command]
fn jet_user_activity(app: AppHandle) {
    let mut inner = state_of(&app).lock();
    inner.interacted = true;
    inner.last_activity = Instant::now();
    // Sir is using the window: never auto-shrink it from under him.
    if inner.mode == Mode::Expanded && inner.reason == ExpandReason::Wake {
        inner.reason = ExpandReason::Manual;
    }
}

#[tauri::command]
fn jet_greeting_done(app: AppHandle) {
    state_of(&app).lock().greeting_done = true;
}

#[tauri::command]
fn jet_autostart_status(app: AppHandle) -> bool {
    app.autolaunch().is_enabled().unwrap_or(false)
}

#[tauri::command]
fn jet_autostart_set(app: AppHandle, enabled: bool) -> bool {
    let manager = app.autolaunch();
    let _ = if enabled { manager.enable() } else { manager.disable() };
    let actual = manager.is_enabled().unwrap_or(false);
    let item = state_of(&app).lock().autostart_item.clone();
    if let Some(item) = item {
        let _ = item.set_checked(actual);
    }
    actual
}

// ---------------------------------------------------------------------------
// Tray
// ---------------------------------------------------------------------------

fn build_tray(app: &AppHandle) -> tauri::Result<()> {
    let open = MenuItem::with_id(app, "open", "Open JET", true, None::<&str>)?;
    let mute = CheckMenuItem::with_id(app, "mute", "Mute Mic", true, false, None::<&str>)?;
    let settings = MenuItem::with_id(app, "settings", "Settings", true, None::<&str>)?;
    let diagnostics = MenuItem::with_id(app, "diagnostics", "Diagnostics", true, None::<&str>)?;
    let autostart_enabled = app.autolaunch().is_enabled().unwrap_or(false);
    let autostart = CheckMenuItem::with_id(
        app,
        "autostart",
        "Start with Windows",
        true,
        autostart_enabled,
        None::<&str>,
    )?;
    let quit = MenuItem::with_id(app, "quit", "Quit JET", true, None::<&str>)?;

    let separator1 = PredefinedMenuItem::separator(app)?;
    let separator2 = PredefinedMenuItem::separator(app)?;
    let separator3 = PredefinedMenuItem::separator(app)?;
    let menu = Menu::new(app)?;
    menu.append(&open)?;
    menu.append(&mute)?;
    menu.append(&separator1)?;
    menu.append(&settings)?;
    menu.append(&diagnostics)?;
    menu.append(&separator2)?;
    menu.append(&autostart)?;
    menu.append(&separator3)?;
    menu.append(&quit)?;

    {
        let mut inner = state_of(app).lock();
        inner.mute_item = Some(mute);
        inner.autostart_item = Some(autostart);
    }

    let mut builder = TrayIconBuilder::with_id(TRAY_ID)
        .tooltip("JET — starting…")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "open" => expand_window(app, ExpandReason::Manual),
            "mute" => toggle_mute(app),
            "settings" => open_ui_action(app, "settings"),
            "diagnostics" => open_ui_action(app, "diagnostics"),
            "autostart" => {
                let enabled = app.autolaunch().is_enabled().unwrap_or(false);
                let _ = jet_autostart_set(app.clone(), !enabled);
            }
            "quit" => quit_app(app),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                toggle_window(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    builder.build(app)?;
    Ok(())
}

// ---------------------------------------------------------------------------
// Entry point
// ---------------------------------------------------------------------------

pub fn run() {
    let state = Arc::new(AppState::new());

    let app = tauri::Builder::default()
        .manage(state)
        // Single instance must be registered first: a second launch just
        // expands the running orb instead of starting a second backend.
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            expand_window(app, ExpandReason::Manual);
        }))
        .plugin(tauri_plugin_autostart::init(
            MacosLauncher::LaunchAgent,
            Some(vec!["--autostart"]),
        ))
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, _shortcut, event| {
                    if event.state() == ShortcutState::Pressed {
                        toggle_window(app);
                    }
                })
                .build(),
        )
        .invoke_handler(tauri::generate_handler![
            jet_bridge_ready,
            jet_ui_action_done,
            jet_expand,
            jet_collapse,
            jet_toggle,
            jet_orb_state,
            jet_user_activity,
            jet_greeting_done,
            jet_autostart_status,
            jet_autostart_set
        ])
        .setup(|app| {
            let handle = app.handle().clone();

            // App data: window-state.json + logs/.
            let data_dir = handle.path().app_data_dir().ok();
            if let Some(dir) = &data_dir {
                let _ = std::fs::create_dir_all(dir.join("logs"));
            }
            let window_state = data_dir
                .as_ref()
                .map(|d| WindowState::load(&window_state::state_file_path(d)))
                .unwrap_or_default();

            // Locate the JET checkout (JET_HOME > exe ancestors > cwd > D:\JET).
            let exe_dir = std::env::current_exe()
                .ok()
                .and_then(|p| p.parent().map(|d| d.to_path_buf()));
            let cwd = std::env::current_dir().ok();
            let jet_home = std::env::var_os("JET_HOME").map(PathBuf::from);
            let candidates = sidecar::project_root_candidates(
                exe_dir.as_deref(),
                cwd.as_deref(),
                jet_home.as_deref(),
                cfg!(windows),
            );
            let project_root = sidecar::resolve_project_root(&candidates);

            {
                let mut inner = state_of(&handle).lock();
                inner.data_dir = data_dir;
                inner.window_state = window_state;
                inner.project_root = project_root.clone();
            }
            match &project_root {
                Some(root) => log_line(&handle, &format!("JET checkout: {root:?}")),
                None => log_line(
                    &handle,
                    "JET checkout not found (looked in JET_HOME, exe folder, cwd, D:\\JET). \
                     Set JET_HOME, sir.",
                ),
            }

            build_tray(&handle)?;

            // Ctrl+Alt+J toggles expand/collapse from anywhere.
            let hotkey = Shortcut::new(Some(Modifiers::CONTROL | Modifiers::ALT), Code::KeyJ);
            if let Err(e) = handle.global_shortcut().register(hotkey) {
                log_line(
                    &handle,
                    &format!("Ctrl+Alt+J registration failed (already in use?): {e}"),
                );
            }

            // Adopt an already-running backend (run_jet.bat / dev server);
            // otherwise spawn our own sidecar. The monitor thread navigates
            // the window once /health answers, then the greeting plays in
            // the full orb before it shrinks to the mini-orb.
            if backend::get_health().is_some() {
                log_line(&handle, "Backend already running on 127.0.0.1:8765; adopting it.");
                let mut inner = state_of(&handle).lock();
                inner.backend.adopted = true;
                inner.backend.healthy = true;
            } else if project_root.is_some() {
                spawn_backend(&handle);
            }

            start_monitor(handle.clone());
            Ok(())
        })
        .on_window_event(|window, event| {
            let app = window.app_handle().clone();
            match event {
                WindowEvent::CloseRequested { api, .. } => {
                    // Frameless orb: closing shrinks to the mini-orb.
                    // Real quit is tray -> Quit JET (kills the sidecar).
                    api.prevent_close();
                    collapse_window(&app);
                }
                WindowEvent::Moved(_) | WindowEvent::Resized(_) => {
                    // Remember mini position / expanded geometry (throttled).
                    let due = {
                        let mut inner = state_of(&app).lock();
                        if inner.last_geometry_save.elapsed() >= Duration::from_millis(500) {
                            inner.last_geometry_save = Instant::now();
                            true
                        } else {
                            false
                        }
                    };
                    if due {
                        if let Some(w) = main_window(&app) {
                            capture_geometry(&app, &w);
                        }
                    }
                }
                _ => {}
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building JET Tauri shell");

    app.run(|app, event| {
        if let RunEvent::ExitRequested { .. } = event {
            shutdown_backend(app);
        }
    });
}
