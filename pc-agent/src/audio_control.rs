use std::collections::HashMap;
use std::path::Path;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use serde::Serialize;
use windows::core::{Interface, GUID, PWSTR};
use windows::Win32::Foundation::{CloseHandle, RPC_E_CHANGED_MODE};
use windows::Win32::Media::Audio::Endpoints::IAudioEndpointVolume;
use windows::Win32::Media::Audio::{
    eConsole, eRender, IAudioSessionControl2, IAudioSessionManager2, IMMDeviceEnumerator,
    ISimpleAudioVolume, MMDeviceEnumerator,
};
use windows::Win32::System::Com::{
    CoCreateInstance, CoInitializeEx, CoUninitialize, CLSCTX_ALL, COINIT_MULTITHREADED,
};
use windows::Win32::System::Threading::{
    OpenProcess, QueryFullProcessImageNameW, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION,
};

const DUCK_STEPS: usize = 6;
const DUCK_STEP_DELAY_MS: u64 = 18;
const RESTORE_STEPS: usize = 8;
const RESTORE_STEP_DELAY_MS: u64 = 18;

#[derive(Debug, Clone, Serialize)]
pub struct VolumeResult {
    pub app: Option<String>,
    pub matched_sessions: usize,
    pub level: Option<f32>,
    pub mute: Option<bool>,
}

/// Normalize an app query or exe filename for forgiving substring matching.
/// `"RocketLeague"` or `"rocket league"` both match `"RocketLeague.exe"`.
pub fn matches_app_name(exe_name: &str, query: &str) -> bool {
    let q = normalize_app_key(query);
    if q.is_empty() {
        return false;
    }
    let stem = exe_name
        .strip_suffix(".exe")
        .or_else(|| exe_name.strip_suffix(".EXE"))
        .unwrap_or(exe_name);
    let target = normalize_app_key(stem);
    let full = normalize_app_key(exe_name);
    target.contains(&q) || full.contains(&q)
}

fn normalize_app_key(s: &str) -> String {
    s.chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .map(|c| c.to_ascii_lowercase())
        .collect()
}

/// Clamp target volume to `[0.0, 1.0]`, applying absolute `level` or relative `delta`.
pub fn compute_target_volume(current: f32, level: Option<f32>, delta: Option<f32>) -> f32 {
    let raw = match (level, delta) {
        (Some(lvl), _) => lvl,
        (None, Some(d)) => current + d,
        (None, None) => current,
    };
    clamp_unit(raw)
}

pub fn clamp_unit(v: f32) -> f32 {
    if v.is_nan() {
        return 0.0;
    }
    v.clamp(0.0, 1.0)
}

pub fn ducked_volume(original: f32, factor: f32) -> f32 {
    clamp_unit(clamp_unit(original) * clamp_unit(factor))
}

pub fn lerp_volume(from: f32, to: f32, step: usize, total_steps: usize) -> f32 {
    if total_steps == 0 || step >= total_steps {
        return clamp_unit(to);
    }
    let t = step as f32 / total_steps as f32;
    clamp_unit(from + (to - from) * t)
}

struct ComGuard {
    should_uninit: bool,
}

impl ComGuard {
    fn init() -> Result<Self, String> {
        unsafe {
            let hr = CoInitializeEx(None, COINIT_MULTITHREADED);
            if hr.is_ok() {
                Ok(Self {
                    should_uninit: true,
                })
            } else if hr == RPC_E_CHANGED_MODE {
                Ok(Self {
                    should_uninit: false,
                })
            } else {
                Err(format!("CoInitializeEx failed: {hr:?}"))
            }
        }
    }
}

impl Drop for ComGuard {
    fn drop(&mut self) {
        if self.should_uninit {
            unsafe { CoUninitialize() };
        }
    }
}

struct SessionEntry {
    pid: u32,
    exe_name: String,
    volume: ISimpleAudioVolume,
}

fn process_exe_name(pid: u32) -> Option<String> {
    if pid == 0 {
        return Some("System".to_string());
    }
    unsafe {
        let handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid).ok()?;
        let mut buf = [0u16; 512];
        let mut len = buf.len() as u32;
        let ok = QueryFullProcessImageNameW(
            handle,
            PROCESS_NAME_WIN32,
            PWSTR(buf.as_mut_ptr()),
            &mut len,
        )
        .is_ok();
        let _ = CloseHandle(handle);
        if !ok || len == 0 {
            return None;
        }
        let full = String::from_utf16_lossy(&buf[..len as usize]);
        Path::new(&full)
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
    }
}

fn enumerate_render_sessions() -> Result<Vec<SessionEntry>, String> {
    unsafe {
        let enumerator: IMMDeviceEnumerator =
            CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL)
                .map_err(|e| format!("MMDeviceEnumerator failed: {e}"))?;
        let device = enumerator
            .GetDefaultAudioEndpoint(eRender, eConsole)
            .map_err(|e| format!("GetDefaultAudioEndpoint failed: {e}"))?;
        let manager: IAudioSessionManager2 = device
            .Activate(CLSCTX_ALL, None)
            .map_err(|e| format!("Activate IAudioSessionManager2 failed: {e}"))?;
        let session_enum = manager
            .GetSessionEnumerator()
            .map_err(|e| format!("GetSessionEnumerator failed: {e}"))?;
        let count = session_enum
            .GetCount()
            .map_err(|e| format!("GetCount failed: {e}"))?;

        let mut out = Vec::with_capacity(count as usize);
        for i in 0..count {
            let Ok(ctrl) = session_enum.GetSession(i) else {
                continue;
            };
            let Ok(ctrl2) = ctrl.cast::<IAudioSessionControl2>() else {
                continue;
            };
            let Ok(volume) = ctrl.cast::<ISimpleAudioVolume>() else {
                continue;
            };
            let pid = ctrl2.GetProcessId().unwrap_or(0);
            let exe_name = process_exe_name(pid).unwrap_or_default();
            out.push(SessionEntry {
                pid,
                exe_name,
                volume,
            });
        }
        Ok(out)
    }
}

/// Set volume or mute for a specific app (matching exe name substring) or master output if `app` is `None`.
pub fn set_app_volume(
    app: Option<&str>,
    level: Option<f32>,
    delta: Option<f32>,
    mute: Option<bool>,
) -> Result<VolumeResult, String> {
    let _com = ComGuard::init()?;

    if let Some(query) = app.map(str::trim).filter(|s| !s.is_empty()) {
        let sessions = enumerate_render_sessions()?;
        let mut matched = 0usize;
        let mut last_level = None;

        for s in sessions {
            if !matches_app_name(&s.exe_name, query) {
                continue;
            }
            unsafe {
                let current = s.volume.GetMasterVolume().unwrap_or(1.0);
                if level.is_some() || delta.is_some() {
                    let target = compute_target_volume(current, level, delta);
                    s.volume
                        .SetMasterVolume(target, &GUID::zeroed())
                        .map_err(|e| format!("SetMasterVolume failed: {e}"))?;
                    last_level = Some(target);
                } else {
                    last_level = Some(current);
                }
                if let Some(m) = mute {
                    s.volume
                        .SetMute(m, &GUID::zeroed())
                        .map_err(|e| format!("SetMute failed: {e}"))?;
                }
            }
            matched += 1;
        }

        return Ok(VolumeResult {
            app: Some(query.to_string()),
            matched_sessions: matched,
            level: last_level,
            mute,
        });
    }

    // Master endpoint volume when `app` is None.
    unsafe {
        let enumerator: IMMDeviceEnumerator =
            CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL)
                .map_err(|e| format!("MMDeviceEnumerator failed: {e}"))?;
        let device = enumerator
            .GetDefaultAudioEndpoint(eRender, eConsole)
            .map_err(|e| format!("GetDefaultAudioEndpoint failed: {e}"))?;
        let endpoint: IAudioEndpointVolume = device
            .Activate(CLSCTX_ALL, None)
            .map_err(|e| format!("Activate IAudioEndpointVolume failed: {e}"))?;

        let current = endpoint.GetMasterVolumeLevelScalar().unwrap_or(1.0);
        let final_level = if level.is_some() || delta.is_some() {
            let target = compute_target_volume(current, level, delta);
            endpoint
                .SetMasterVolumeLevelScalar(target, &GUID::zeroed())
                .map_err(|e| format!("SetMasterVolumeLevelScalar failed: {e}"))?;
            target
        } else {
            current
        };
        if let Some(m) = mute {
            endpoint
                .SetMute(m, &GUID::zeroed())
                .map_err(|e| format!("SetMute failed: {e}"))?;
        }
        Ok(VolumeResult {
            app: None,
            matched_sessions: 1,
            level: Some(final_level),
            mute,
        })
    }
}

/// Shared smooth audio ducker that tracks original per-PID volumes and restores them reliably.
#[derive(Clone, Default)]
pub struct AudioDucker {
    state: Arc<Mutex<DuckState>>,
}

#[derive(Default)]
struct DuckState {
    depth: usize,
    saved_volumes: HashMap<u32, f32>,
}

impl AudioDucker {
    pub fn new() -> Self {
        Self::default()
    }

    /// Acquire a RAII duck guard. Dropping it always restores exact original volumes.
    pub fn acquire(&self, factor: f32) -> DuckGuard {
        let should_duck = {
            let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
            st.depth += 1;
            st.depth == 1
        };
        if should_duck {
            let saved = apply_smooth_duck(factor);
            let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
            st.saved_volumes = saved;
        }
        DuckGuard {
            ducker: self.clone(),
        }
    }

    fn release(&self) {
        let to_restore = {
            let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
            if st.depth == 0 {
                return;
            }
            st.depth -= 1;
            if st.depth == 0 {
                Some(std::mem::take(&mut st.saved_volumes))
            } else {
                None
            }
        };
        if let Some(saved) = to_restore {
            if !saved.is_empty() {
                apply_smooth_restore(&saved);
            }
        }
    }
}

pub struct DuckGuard {
    ducker: AudioDucker,
}

impl Drop for DuckGuard {
    fn drop(&mut self) {
        self.ducker.release();
    }
}

fn apply_smooth_duck(factor: f32) -> HashMap<u32, f32> {
    let mut saved = HashMap::new();
    let Ok(_com) = ComGuard::init() else {
        return saved;
    };
    let Ok(sessions) = enumerate_render_sessions() else {
        return saved;
    };
    let self_pid = std::process::id();

    let mut targets: Vec<(ISimpleAudioVolume, f32, f32)> = Vec::new();
    for s in sessions {
        if s.pid == 0 || s.pid == self_pid {
            continue;
        }
        let orig = unsafe { s.volume.GetMasterVolume().unwrap_or(1.0) };
        if orig <= 0.01 {
            continue;
        }
        saved.entry(s.pid).or_insert(orig);
        let dst = ducked_volume(orig, factor);
        targets.push((s.volume, orig, dst));
    }

    for step in 1..=DUCK_STEPS {
        for (vol, orig, dst) in &targets {
            let v = lerp_volume(*orig, *dst, step, DUCK_STEPS);
            unsafe {
                let _ = vol.SetMasterVolume(v, &GUID::zeroed());
            }
        }
        if step < DUCK_STEPS {
            thread::sleep(Duration::from_millis(DUCK_STEP_DELAY_MS));
        }
    }

    saved
}

fn apply_smooth_restore(saved: &HashMap<u32, f32>) {
    let Ok(_com) = ComGuard::init() else {
        return;
    };
    let Ok(sessions) = enumerate_render_sessions() else {
        return;
    };

    let mut targets: Vec<(ISimpleAudioVolume, f32, f32)> = Vec::new();
    for s in sessions {
        if let Some(&orig) = saved.get(&s.pid) {
            let cur = unsafe { s.volume.GetMasterVolume().unwrap_or(orig) };
            targets.push((s.volume, cur, clamp_unit(orig)));
        }
    }

    for step in 1..=RESTORE_STEPS {
        for (vol, cur, orig) in &targets {
            let v = lerp_volume(*cur, *orig, step, RESTORE_STEPS);
            unsafe {
                let _ = vol.SetMasterVolume(v, &GUID::zeroed());
            }
        }
        if step < RESTORE_STEPS {
            thread::sleep(Duration::from_millis(RESTORE_STEP_DELAY_MS));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn app_name_matching_handles_case_spaces_and_exe() {
        assert!(matches_app_name("RocketLeague.exe", "RocketLeague"));
        assert!(matches_app_name("RocketLeague.exe", "rocket league"));
        assert!(matches_app_name("Spotify.exe", "spot"));
        assert!(matches_app_name("Discord.exe", "discord.exe"));
        assert!(!matches_app_name("Spotify.exe", "Discord"));
        assert!(!matches_app_name("Spotify.exe", "   "));
    }

    #[test]
    fn volume_clamping_and_deltas() {
        assert!((compute_target_volume(0.6, Some(0.3), None) - 0.3).abs() < 1e-6);
        assert!((compute_target_volume(0.6, Some(1.5), None) - 1.0).abs() < 1e-6);
        assert!((compute_target_volume(0.6, Some(-0.2), None) - 0.0).abs() < 1e-6);
        assert!((compute_target_volume(0.6, None, Some(-0.25)) - 0.35).abs() < 1e-6);
        assert!((compute_target_volume(0.1, None, Some(-0.5)) - 0.0).abs() < 1e-6);
        assert!((compute_target_volume(0.9, None, Some(0.5)) - 1.0).abs() < 1e-6);
    }

    #[test]
    fn ducking_and_restore_ramp_math() {
        let orig = 0.8;
        let ducked = ducked_volume(orig, 0.55);
        assert!((ducked - 0.44).abs() < 1e-5);
        assert!((lerp_volume(orig, ducked, 0, 6) - orig).abs() < 1e-5);
        assert!((lerp_volume(orig, ducked, 6, 6) - ducked).abs() < 1e-5);
        // Restore ramp reaches exact original volume
        assert!((lerp_volume(ducked, orig, 8, 8) - orig).abs() < 1e-5);
        assert!((lerp_volume(ducked, orig, 4, 8) - 0.62).abs() < 1e-5);
    }
}
