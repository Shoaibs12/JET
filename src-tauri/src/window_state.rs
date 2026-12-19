//! Remembered window geometry (logical pixels), persisted as JSON in the
//! Tauri app-data directory (`%APPDATA%\com.jet.assistant\window-state.json`
//! on Windows). The mini-orb position is remembered across restarts; the
//! expanded size/position too, so Ctrl+Alt+J restores JET as sir left it.

use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

/// Mini-orb window size (logical px). The orb canvas is CSS-scaled down by
/// static/tauri-bridge.js; the extra room is for the mute/quiet badge.
pub const MINI_WIDTH: f64 = 184.0;
pub const MINI_HEIGHT: f64 = 184.0;

/// Default expanded window size (matches tauri.conf.json).
pub const EXPANDED_WIDTH: f64 = 1280.0;
pub const EXPANDED_HEIGHT: f64 = 800.0;

/// Margin from the screen edge for the default bottom-right mini-orb spot.
pub const EDGE_MARGIN: f64 = 24.0;
/// Extra bottom margin so the default spot clears the Windows taskbar.
pub const TASKBAR_ALLOWANCE: f64 = 72.0;

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct MiniPos {
    pub x: f64,
    pub y: f64,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct ExpandedGeom {
    pub x: f64,
    pub y: f64,
    pub width: f64,
    pub height: f64,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct WindowState {
    pub mini: Option<MiniPos>,
    pub expanded: Option<ExpandedGeom>,
}

impl WindowState {
    pub fn load(path: &Path) -> Self {
        std::fs::read_to_string(path)
            .ok()
            .and_then(|text| serde_json::from_str(&text).ok())
            .unwrap_or_default()
    }

    pub fn save(&self, path: &Path) {
        if let Some(parent) = path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        if let Ok(text) = serde_json::to_string_pretty(self) {
            let _ = std::fs::write(path, text);
        }
    }
}

pub fn state_file_path(app_data_dir: &Path) -> PathBuf {
    app_data_dir.join("window-state.json")
}

/// Default mini-orb position: bottom-right of the monitor (logical px),
/// clear of the taskbar. `monitor` is `(x, y, width, height)` logical.
pub fn bottom_right(monitor: (f64, f64, f64, f64), width: f64, height: f64) -> (f64, f64) {
    let (mx, my, mw, mh) = monitor;
    (
        mx + mw - width - EDGE_MARGIN,
        my + mh - height - TASKBAR_ALLOWANCE,
    )
}

/// Clamp a window position so the window stays fully on the monitor
/// (e.g. remembered position from a monitor that is no longer attached).
pub fn clamp_to_monitor(
    pos: (f64, f64),
    size: (f64, f64),
    monitor: (f64, f64, f64, f64),
) -> (f64, f64) {
    let (mx, my, mw, mh) = monitor;
    let max_x = (mx + mw - size.0).max(mx);
    let max_y = (my + mh - size.1).max(my);
    (pos.0.clamp(mx, max_x), pos.1.clamp(my, max_y))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bottom_right_clears_taskbar() {
        // 1920x1080 monitor at origin, mini-orb 184x184.
        let (x, y) = bottom_right((0.0, 0.0, 1920.0, 1080.0), MINI_WIDTH, MINI_HEIGHT);
        assert_eq!(x, 1920.0 - 184.0 - 24.0);
        assert_eq!(y, 1080.0 - 184.0 - 72.0);
    }

    #[test]
    fn clamp_pulls_offscreen_window_back() {
        let (x, y) = clamp_to_monitor(
            (5000.0, -300.0),
            (MINI_WIDTH, MINI_HEIGHT),
            (0.0, 0.0, 1920.0, 1080.0),
        );
        assert_eq!(x, 1920.0 - MINI_WIDTH);
        assert_eq!(y, 0.0);
    }

    #[test]
    fn state_round_trips_through_json() {
        let state = WindowState {
            mini: Some(MiniPos { x: 1700.0, y: 820.0 }),
            expanded: Some(ExpandedGeom {
                x: 100.0,
                y: 80.0,
                width: 1280.0,
                height: 800.0,
            }),
        };
        let text = serde_json::to_string(&state).expect("serialize");
        let back: WindowState = serde_json::from_str(&text).expect("deserialize");
        assert_eq!(state, back);
    }
}
