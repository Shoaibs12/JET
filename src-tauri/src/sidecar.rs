//! Python sidecar management for JET (Brick 4).
//!
//! The Tauri shell owns the lifecycle of the existing Python FastAPI backend
//! (`server.py`, 127.0.0.1:8765) in the user's JET checkout:
//!
//! * project root discovery (`JET_HOME`, exe dir + ancestors, cwd, `D:\JET`)
//! * Python discovery (`.venv` first, then the `py` launcher, then `python`)
//! * spawn with thread caps (learning.md: cap at 4 on the Ryzen 5 5500U),
//!   no console window on Windows, stdout/stderr to a log file
//! * restart policy: at most [`MAX_RESTARTS`] restarts with backoff
//! * clean shutdown of the whole process tree (learning.md Lesson 3:
//!   `.venv\Scripts\python.exe` is a launcher stub that spawns the real
//!   interpreter as a child, so killing only the parent PID orphans
//!   `server.py` holding port 8765 — hence `taskkill /T` on Windows)
//!
//! Command construction is kept in pure functions so it can be mirrored and
//! tested without a Windows machine (`test_brick4.py`).

use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::Duration;

/// Backend bind address. Must stay loopback-only (keys live in `.env`,
/// loaded by the Python side; the shell never reads or forwards them).
pub const BACKEND_HOST: &str = "127.0.0.1";
pub const BACKEND_PORT: u16 = 8765;
pub const BACKEND_URL: &str = "http://127.0.0.1:8765/";

/// Maximum automatic sidecar restarts after crashes before giving up and
/// surfacing the failure in the tray / UI instead of crash-looping.
pub const MAX_RESTARTS: u32 = 3;

/// A healthy run at least this long resets the restart counter.
pub const HEALTHY_RESET_AFTER: Duration = Duration::from_secs(300);

/// Thread caps from learning.md (8 GB RAM target, cap everything at 4).
pub const THREAD_CAP_ENV: &[(&str, &str)] = &[
    ("OMP_NUM_THREADS", "4"),
    ("MKL_NUM_THREADS", "4"),
    ("OPENBLAS_NUM_THREADS", "4"),
    ("NUMEXPR_NUM_THREADS", "4"),
    ("TORCH_NUM_THREADS", "4"),
    ("CT2_NUM_THREADS", "4"),
    ("ORT_INTRA_OP_NUM_THREADS", "4"),
    ("ORT_INTER_OP_NUM_THREADS", "4"),
];

/// A fully-resolved sidecar launch command (pure data, no process yet).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SidecarCommand {
    pub program: PathBuf,
    pub args: Vec<String>,
    pub cwd: PathBuf,
    pub env: Vec<(String, String)>,
}

/// Ordered Python candidates for a JET checkout: `(program, prefix_args)`.
///
/// 1. `.venv\Scripts\python.exe` (Windows) / `.venv/bin/python` (Unix) —
///    the isolated Python 3.12 environment JET is developed against.
/// 2. Windows `py` launcher pinned to 3.12, then any 3.x.
/// 3. `python` / `python3` from PATH as a last resort.
pub fn python_candidates(root: &Path, windows: bool) -> Vec<(PathBuf, Vec<String>)> {
    let mut out: Vec<(PathBuf, Vec<String>)> = Vec::new();
    if windows {
        out.push((root.join(".venv").join("Scripts").join("python.exe"), Vec::new()));
        out.push((PathBuf::from("py"), vec!["-3.12".to_string()]));
        out.push((PathBuf::from("py"), vec!["-3".to_string()]));
        out.push((PathBuf::from("python"), Vec::new()));
    } else {
        out.push((root.join(".venv").join("bin").join("python"), Vec::new()));
        out.push((PathBuf::from("python3"), Vec::new()));
        out.push((PathBuf::from("python"), Vec::new()));
    }
    out
}

/// Pick the first candidate that exists on disk; bare launcher names
/// (`py`, `python`) have no path separator and are trusted to PATH lookup
/// at spawn time. `exists` is injected so this is unit-testable.
pub fn resolve_python(
    root: &Path,
    windows: bool,
    exists: impl Fn(&Path) -> bool,
) -> (PathBuf, Vec<String>) {
    let candidates = python_candidates(root, windows);
    for (program, prefix) in &candidates {
        let is_bare_name = program.parent().map(|p| p.as_os_str().is_empty()).unwrap_or(true);
        if is_bare_name || exists(program) {
            return (program.clone(), prefix.clone());
        }
    }
    // Unreachable in practice (bare-name fallback always matches), but never
    // panic in the shell: fall back to the last candidate.
    candidates
        .last()
        .cloned()
        .unwrap_or_else(|| (PathBuf::from("python"), Vec::new()))
}

/// Build the exact command used to launch `server.py` from `root`.
pub fn build_sidecar_command(
    root: &Path,
    windows: bool,
    exists: impl Fn(&Path) -> bool,
) -> SidecarCommand {
    let (program, mut args) = resolve_python(root, windows, exists);
    args.push("server.py".to_string());
    let mut env: Vec<(String, String)> = THREAD_CAP_ENV
        .iter()
        .map(|(k, v)| (k.to_string(), v.to_string()))
        .collect();
    env.push(("PYTHONUNBUFFERED".to_string(), "1".to_string()));
    // Lets the backend/UI know it is running inside the Tauri shell.
    env.push(("JET_SHELL".to_string(), "tauri".to_string()));
    SidecarCommand {
        program,
        args,
        cwd: root.to_path_buf(),
        env,
    }
}

/// Candidate JET checkout locations, most specific first.
///
/// The portable layout (Brick 4) is `jet.exe` copied into the repo root, or
/// `npm run tauri dev` from the repo (exe under `src-tauri/target/...`, so
/// ancestors are searched). An installed bundle (Brick 7) will bundle the
/// backend; until then `JET_HOME` points the shell at the checkout.
pub fn project_root_candidates(
    exe_dir: Option<&Path>,
    cwd: Option<&Path>,
    jet_home: Option<&Path>,
    windows: bool,
) -> Vec<PathBuf> {
    let mut out: Vec<PathBuf> = Vec::new();
    let mut push = |p: PathBuf| {
        if !out.contains(&p) {
            out.push(p);
        }
    };
    if let Some(home) = jet_home {
        push(home.to_path_buf());
    }
    if let Some(dir) = exe_dir {
        // exe dir itself, then up to 4 ancestors
        // (src-tauri/target/release -> src-tauri/target -> src-tauri -> repo).
        let mut cur: Option<&Path> = Some(dir);
        for _ in 0..5 {
            match cur {
                Some(p) => {
                    push(p.to_path_buf());
                    cur = p.parent();
                }
                None => break,
            }
        }
    }
    if let Some(dir) = cwd {
        push(dir.to_path_buf());
        if let Some(parent) = dir.parent() {
            push(parent.to_path_buf());
        }
    }
    if windows {
        // Ted's checkout location per learning.md (D:\JET\.venv).
        push(PathBuf::from(r"D:\JET"));
    }
    out
}

/// A directory is a JET checkout if it has the backend entry point and UI.
pub fn is_jet_root(dir: &Path) -> bool {
    dir.join("server.py").is_file() && dir.join("static").join("index.html").is_file()
}

pub fn resolve_project_root(candidates: &[PathBuf]) -> Option<PathBuf> {
    candidates.iter().find(|p| is_jet_root(p)).cloned()
}

/// Backoff before restart number `restart_index` (0-based), or `None` when
/// the restart budget ([`MAX_RESTARTS`]) is exhausted: 1s, 2s, 4s.
pub fn restart_delay(restart_index: u32) -> Option<Duration> {
    if restart_index >= MAX_RESTARTS {
        return None;
    }
    Some(Duration::from_secs(1u64 << restart_index))
}

/// Spawn the sidecar, appending stdout/stderr to `log_path`.
pub fn spawn_sidecar(cmd: &SidecarCommand, log_path: &Path) -> std::io::Result<Child> {
    if let Some(parent) = log_path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let log = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(log_path)?;
    let log_err = log.try_clone()?;

    let mut command = Command::new(&cmd.program);
    command
        .args(&cmd.args)
        .current_dir(&cmd.cwd)
        .envs(cmd.env.iter().cloned())
        .stdin(Stdio::null())
        .stdout(Stdio::from(log))
        .stderr(Stdio::from(log_err));

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        // CREATE_NO_WINDOW: no console flash behind the orb.
        command.creation_flags(0x0800_0000);
    }

    command.spawn()
}

/// Terminate the sidecar and its whole process tree, then reap it.
///
/// Windows: `taskkill /PID <pid> /T /F` (Lesson 3 — the `.venv` launcher
/// stub's child is the real server). Unix (dev only): TERM the children,
/// then the child itself.
pub fn kill_process_tree(child: &mut Child) {
    let pid = child.id();
    #[cfg(windows)]
    {
        let _ = Command::new("taskkill")
            .args(["/PID", &pid.to_string(), "/T", "/F"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    #[cfg(not(windows))]
    {
        let _ = Command::new("pkill")
            .args(["-TERM", "-P", &pid.to_string()])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
        let _ = child.kill();
    }
    // Reap (bounded): taskkill /F should already have ended it.
    for _ in 0..50 {
        match child.try_wait() {
            Ok(Some(_)) => return,
            Ok(None) => std::thread::sleep(Duration::from_millis(100)),
            Err(_) => return,
        }
    }
    let _ = child.kill();
    let _ = child.wait();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn venv_python_wins_on_windows() {
        let root = Path::new(r"D:\JET");
        let (program, args) = resolve_python(root, true, |_| true);
        assert!(program.ends_with(r".venv\Scripts\python.exe") || program.ends_with("python.exe"));
        assert!(args.is_empty());
    }

    #[test]
    fn py_launcher_fallback_when_no_venv() {
        let root = Path::new(r"D:\JET");
        let (program, args) = resolve_python(root, true, |_| false);
        assert_eq!(program, PathBuf::from("py"));
        assert_eq!(args, vec!["-3.12".to_string()]);
    }

    #[test]
    fn command_runs_server_py_with_thread_caps() {
        let root = Path::new("/home/ted/JET");
        let cmd = build_sidecar_command(root, false, |_| true);
        assert_eq!(cmd.args.last().map(|s| s.as_str()), Some("server.py"));
        assert_eq!(cmd.cwd, root);
        assert!(cmd.env.contains(&("OMP_NUM_THREADS".to_string(), "4".to_string())));
    }

    #[test]
    fn restart_budget_is_three_with_backoff() {
        assert_eq!(restart_delay(0), Some(Duration::from_secs(1)));
        assert_eq!(restart_delay(1), Some(Duration::from_secs(2)));
        assert_eq!(restart_delay(2), Some(Duration::from_secs(4)));
        assert_eq!(restart_delay(3), None);
    }
}
