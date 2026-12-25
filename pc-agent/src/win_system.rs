use std::mem::size_of;
use std::ptr;

use windows::core::w;
use windows::Win32::Foundation::{BOOL, HANDLE, HGLOBAL};
use windows::Win32::Graphics::Dwm::DwmGetColorizationColor;
use windows::Win32::System::DataExchange::{
    CloseClipboard, EmptyClipboard, GetClipboardData, OpenClipboard, SetClipboardData,
};
use windows::Win32::System::Memory::{GlobalAlloc, GlobalLock, GlobalUnlock, GMEM_MOVEABLE};
use windows::Win32::System::Registry::{RegGetValueW, HKEY_CURRENT_USER, RRF_RT_REG_DWORD};
use windows::Win32::System::SystemInformation::GetTickCount;
use windows::Win32::UI::Input::KeyboardAndMouse::{GetLastInputInfo, LASTINPUTINFO};
use windows::Win32::UI::Shell::{
    SHQueryUserNotificationState, QUERY_USER_NOTIFICATION_STATE, QUNS_BUSY,
    QUNS_RUNNING_D3D_FULL_SCREEN,
};

const CF_UNICODETEXT: u32 = 13;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Rgb {
    pub r: u8,
    pub g: u8,
    pub b: u8,
}

impl Rgb {
    pub const fn new(r: u8, g: u8, b: u8) -> Self {
        Self { r, g, b }
    }

    /// Win32 COLORREF is `0x00BBGGRR`.
    pub const fn to_colorref(self) -> u32 {
        (self.r as u32) | ((self.g as u32) << 8) | ((self.b as u32) << 16)
    }

    /// Premultiplied BGRA pixel for 32-bit DIB sections (`0xAARRGGBB`).
    pub fn to_bgra_premul(self, alpha: u8) -> u32 {
        let a = alpha as u32;
        let r = ((self.r as u32) * a + 127) / 255;
        let g = ((self.g as u32) * a + 127) / 255;
        let b = ((self.b as u32) * a + 127) / 255;
        (a << 24) | (r << 16) | (g << 8) | b
    }
}

/// Parse `HKCU\Software\Microsoft\Windows\DWM\AccentColor` (DWORD `0xAABBGGRR`).
pub fn parse_abgr_accent(abgr: u32) -> Rgb {
    Rgb {
        r: (abgr & 0xFF) as u8,
        g: ((abgr >> 8) & 0xFF) as u8,
        b: ((abgr >> 16) & 0xFF) as u8,
    }
}

/// Parse `DwmGetColorizationColor` (DWORD `0xAARRGGBB`).
pub fn parse_argb_colorization(argb: u32) -> Rgb {
    Rgb {
        r: ((argb >> 16) & 0xFF) as u8,
        g: ((argb >> 8) & 0xFF) as u8,
        b: (argb & 0xFF) as u8,
    }
}

/// Read the live Windows Accent Color from Registry DWM AccentColor, falling back to DWM API.
pub fn read_windows_accent_color() -> Rgb {
    unsafe {
        let mut dword: u32 = 0;
        let mut size: u32 = size_of::<u32>() as u32;
        let status = RegGetValueW(
            HKEY_CURRENT_USER,
            w!(r"Software\Microsoft\Windows\DWM"),
            w!("AccentColor"),
            RRF_RT_REG_DWORD,
            None,
            Some((&mut dword as *mut u32).cast()),
            Some(&mut size),
        );
        if status.is_ok() && dword != 0 {
            return parse_abgr_accent(dword);
        }

        let mut argb: u32 = 0;
        let mut opaque = BOOL(0);
        if DwmGetColorizationColor(&mut argb, &mut opaque).is_ok() && argb != 0 {
            return parse_argb_colorization(argb);
        }
    }
    // Clean default Windows accent fallback if both queries fail.
    Rgb::new(0x4C, 0xC2, 0xFF)
}

/// Pure check for whether a notification state represents fullscreen-exclusive / busy mode.
pub fn is_fullscreen_notification_state(state: QUERY_USER_NOTIFICATION_STATE) -> bool {
    state == QUNS_RUNNING_D3D_FULL_SCREEN || state == QUNS_BUSY
}

/// Returns true when a fullscreen-exclusive app (e.g. Direct3D game) is active.
pub fn is_fullscreen_exclusive() -> bool {
    unsafe {
        match SHQueryUserNotificationState() {
            Ok(state) => is_fullscreen_notification_state(state),
            Err(_) => false,
        }
    }
}

/// Compute user idle seconds from 32-bit tick counts, safe across 49.7-day wraparound.
pub fn compute_idle_seconds(now_tick_ms: u32, last_input_ms: u32) -> u64 {
    (now_tick_ms.wrapping_sub(last_input_ms) / 1000) as u64
}

/// Returns seconds since the user's last keyboard or mouse input.
pub fn idle_seconds() -> u64 {
    unsafe {
        let mut info = LASTINPUTINFO {
            cbSize: size_of::<LASTINPUTINFO>() as u32,
            dwTime: 0,
        };
        if GetLastInputInfo(&mut info).as_bool() {
            let now = GetTickCount();
            compute_idle_seconds(now, info.dwTime)
        } else {
            0
        }
    }
}

struct ClipboardGuard;

impl Drop for ClipboardGuard {
    fn drop(&mut self) {
        unsafe {
            let _ = CloseClipboard();
        }
    }
}

/// Read UTF-8 text from the native Windows clipboard.
pub fn get_clipboard_text() -> Result<String, String> {
    unsafe {
        OpenClipboard(None).map_err(|e| format!("OpenClipboard failed: {e}"))?;
        let _guard = ClipboardGuard;

        let handle = match GetClipboardData(CF_UNICODETEXT) {
            Ok(h) if !h.is_invalid() => h,
            _ => return Ok(String::new()),
        };

        let ptr = GlobalLock(HGLOBAL(handle.0)) as *const u16;
        if ptr.is_null() {
            return Err("GlobalLock failed on clipboard data".to_string());
        }

        let mut len = 0usize;
        while *ptr.add(len) != 0 {
            len += 1;
        }
        let slice = std::slice::from_raw_parts(ptr, len);
        let text = String::from_utf16_lossy(slice);
        let _ = GlobalUnlock(HGLOBAL(handle.0));
        Ok(text)
    }
}

/// Write UTF-8 text to the native Windows clipboard.
pub fn set_clipboard_text(text: &str) -> Result<(), String> {
    let utf16: Vec<u16> = text.encode_utf16().chain(std::iter::once(0)).collect();
    let bytes = utf16.len() * size_of::<u16>();

    unsafe {
        OpenClipboard(None).map_err(|e| format!("OpenClipboard failed: {e}"))?;
        let _guard = ClipboardGuard;

        EmptyClipboard().map_err(|e| format!("EmptyClipboard failed: {e}"))?;

        let hmem = GlobalAlloc(GMEM_MOVEABLE, bytes)
            .map_err(|e| format!("GlobalAlloc failed: {e}"))?;
        let dst = GlobalLock(hmem) as *mut u16;
        if dst.is_null() {
            return Err("GlobalLock failed for clipboard write".to_string());
        }
        ptr::copy_nonoverlapping(utf16.as_ptr(), dst, utf16.len());
        let _ = GlobalUnlock(hmem);

        SetClipboardData(CF_UNICODETEXT, HANDLE(hmem.0))
            .map_err(|e| format!("SetClipboardData failed: {e}"))?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows::Win32::UI::Shell::{
        QUNS_ACCEPTS_NOTIFICATIONS, QUNS_NOT_PRESENT, QUNS_PRESENTATION_MODE, QUNS_QUIET_TIME,
    };

    #[test]
    fn parses_dwm_abgr_registry_accent() {
        // 0xFF_D4_78_00 => R=0x00, G=0x78, B=0xD4 (Windows blue)
        assert_eq!(parse_abgr_accent(0xFFD47800), Rgb::new(0x00, 0x78, 0xD4));
    }

    #[test]
    fn parses_dwm_argb_colorization() {
        // 0xC4_1A_73_E8 => R=0x1A, G=0x73, B=0xE8
        assert_eq!(
            parse_argb_colorization(0xC41A73E8),
            Rgb::new(0x1A, 0x73, 0xE8)
        );
    }

    #[test]
    fn fullscreen_state_detection_matches_only_exclusive_or_busy() {
        assert!(is_fullscreen_notification_state(
            QUNS_RUNNING_D3D_FULL_SCREEN
        ));
        assert!(is_fullscreen_notification_state(QUNS_BUSY));
        assert!(!is_fullscreen_notification_state(QUNS_ACCEPTS_NOTIFICATIONS));
        assert!(!is_fullscreen_notification_state(QUNS_NOT_PRESENT));
        assert!(!is_fullscreen_notification_state(QUNS_QUIET_TIME));
        assert!(!is_fullscreen_notification_state(QUNS_PRESENTATION_MODE));
    }

    #[test]
    fn idle_seconds_handles_u32_wraparound() {
        assert_eq!(compute_idle_seconds(10_500, 5_500), 5);
        // Wrapped past u32::MAX by 2 seconds
        assert_eq!(compute_idle_seconds(1_000, u32::MAX - 999), 2);
    }
}
