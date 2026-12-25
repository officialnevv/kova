use std::cell::RefCell;
use std::collections::VecDeque;
use std::mem::{size_of, zeroed};
use std::ptr;
use std::sync::atomic::{AtomicIsize, Ordering};
use std::sync::{Arc, Mutex};

use windows::core::{w, PCWSTR};
use windows::Win32::Foundation::{COLORREF, HINSTANCE, HWND, LPARAM, LRESULT, POINT, RECT, SIZE, WPARAM};
use windows::Win32::Graphics::Gdi::{
    BeginPaint, CreateCompatibleDC, CreateDIBSection, CreateFontW, CreatePen, CreateSolidBrush,
    DeleteDC, DeleteObject, DrawTextW, EndPaint, FillRect, GetDC, InvalidateRect, ReleaseDC,
    SelectObject, SetBkColor, SetBkMode, SetTextColor, AC_SRC_ALPHA, AC_SRC_OVER,
    ANTIALIASED_QUALITY, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, BLENDFUNCTION, CLIP_DEFAULT_PRECIS, DEFAULT_CHARSET,
    DEFAULT_PITCH, DIB_RGB_COLORS, DT_END_ELLIPSIS, DT_LEFT, DT_NOPREFIX, DT_SINGLELINE,
    DT_VCENTER, DT_WORDBREAK, FF_SWISS, FW_NORMAL, FW_SEMIBOLD, HBITMAP, HBRUSH, HDC, HFONT,
    OUT_DEFAULT_PRECIS, PAINTSTRUCT, PS_SOLID, Rectangle, TRANSPARENT,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::HiDpi::{
    GetDpiForSystem, SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    RegisterHotKey, SetFocus, UnregisterHotKey, MOD_ALT, MOD_NOREPEAT, VK_ESCAPE, VK_RETURN,
    VK_SPACE,
};
use windows::Win32::UI::Shell::{
    Shell_NotifyIconW, NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE, NOTIFYICONDATAW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    AppendMenuW, CallWindowProcW, CreateIconIndirect, CreatePopupMenu, CreateWindowExW,
    DefWindowProcW, DestroyIcon, DestroyMenu, DestroyWindow, DispatchMessageW, GetCursorPos,
    GetMessageW, GetWindowTextLengthW, GetWindowTextW, KillTimer, PostMessageW, PostQuitMessage,
    RegisterClassW, SetForegroundWindow, SetTimer, SetWindowLongPtrW, SetWindowPos,
    SetWindowTextW, ShowWindow, SystemParametersInfoW, TrackPopupMenu, TranslateMessage,
    UpdateLayeredWindow, CS_HREDRAW, CS_VREDRAW, ES_AUTOHSCROLL, GWLP_WNDPROC, HICON, HWND_TOPMOST,
    ICONINFO, MF_STRING, MSG, SPI_GETWORKAREA, SWP_NOACTIVATE, SWP_NOSIZE, SWP_NOZORDER, SW_HIDE,
    SW_SHOW, SW_SHOWNOACTIVATE, SYSTEM_PARAMETERS_INFO_UPDATE_FLAGS, TPM_BOTTOMALIGN, TPM_LEFTALIGN,
    TPM_RIGHTBUTTON, ULW_ALPHA, WA_INACTIVE, WM_ACTIVATE, WM_APP, WM_CHAR, WM_COMMAND,
    WM_CTLCOLOREDIT, WM_DESTROY, WM_HOTKEY, WM_KEYDOWN, WM_LBUTTONUP, WM_PAINT, WM_RBUTTONUP,
    WM_TIMER, WNDCLASSW, WS_CHILD, WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_POPUP, WS_VISIBLE,
};

use crate::voice::VoiceController;
use crate::win_system::{is_fullscreen_exclusive, read_windows_accent_color, Rgb};

// Theme palette (solid neutral dark charcoal, crisp 1px borders, no glass/blur).
const BG_SURFACE: Rgb = Rgb::new(0x14, 0x14, 0x14);
const BG_CARD: Rgb = Rgb::new(0x1C, 0x1C, 0x1C);
const BORDER_SUBTLE: Rgb = Rgb::new(0x2C, 0x2C, 0x2C);
const TEXT_PRIMARY: Rgb = Rgb::new(0xF2, 0xF2, 0xF2);
const TEXT_MUTED: Rgb = Rgb::new(0xB4, 0xB4, 0xB4);

const WM_KOVA_TRAY: u32 = WM_APP + 1;
const WM_KOVA_UI_CMD: u32 = WM_APP + 2;

const HOTKEY_ALT_SPACE: i32 = 1;
const TRAY_UID: u32 = 101;
const MENU_QUICK_ASK: usize = 1001;
const MENU_TEST_PILL: usize = 1002;
const MENU_QUIT: usize = 1003;

const TIMER_PILL_ANIM: usize = 201;
const TIMER_PILL_AUTOHIDE: usize = 202;
const TIMER_TOAST_HIDE: usize = 203;
const TOAST_DURATION_MS: u32 = 6000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PillState {
    Listening,
    Thinking,
    Speaking,
    Done,
}

#[derive(Debug, Clone)]
pub enum UiCommand {
    ShowPill { state: PillState, subtitle: String },
    UpdateLevel(f32),
    HidePill,
    ShowToast { title: String, body: String },
}

/// Thread-safe sender that dispatches UI updates onto the Win32 message thread.
#[derive(Clone)]
pub struct UiSender {
    queue: Arc<Mutex<VecDeque<UiCommand>>>,
    tray_hwnd: Arc<AtomicIsize>,
}

impl UiSender {
    pub fn new() -> Self {
        Self {
            queue: Arc::new(Mutex::new(VecDeque::new())),
            tray_hwnd: Arc::new(AtomicIsize::new(0)),
        }
    }

    pub fn send(&self, cmd: UiCommand) {
        if let Ok(mut q) = self.queue.lock() {
            q.push_back(cmd);
        }
        let raw = self.tray_hwnd.load(Ordering::SeqCst);
        if raw != 0 {
            unsafe {
                let _ = PostMessageW(HWND(raw as *mut _), WM_KOVA_UI_CMD, WPARAM(0), LPARAM(0));
            }
        }
    }

    fn bind_hwnd(&self, hwnd: HWND) {
        self.tray_hwnd.store(hwnd.0 as isize, Ordering::SeqCst);
        unsafe {
            let _ = PostMessageW(hwnd, WM_KOVA_UI_CMD, WPARAM(0), LPARAM(0));
        }
    }

    fn drain(&self) -> Vec<UiCommand> {
        let Ok(mut q) = self.queue.lock() else {
            return Vec::new();
        };
        q.drain(..).collect()
    }
}

impl Default for UiSender {
    fn default() -> Self {
        Self::new()
    }
}

struct UiRuntime {
    sender: UiSender,
    controller: VoiceController,
    dpi: i32,
    accent: Rgb,
    tray_hwnd: HWND,
    pill_hwnd: HWND,
    toast_hwnd: HWND,
    quickbar_hwnd: HWND,
    quickbar_edit: HWND,
    edit_brush: HBRUSH,
    font_regular: HFONT,
    font_bold: HFONT,
    tray_icon: HICON,
    pill_visible: bool,
    pill_state: PillState,
    pill_subtitle: String,
    pill_level: f32,
    anim_tick: u32,
}

thread_local! {
    static UI_RUNTIME: RefCell<Option<UiRuntime>> = const { RefCell::new(None) };
}
static ORIG_EDIT_PROC: AtomicIsize = AtomicIsize::new(0);

unsafe extern "system" fn default_wnd_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    DefWindowProcW(hwnd, msg, wparam, lparam)
}

/// Run the Win32 tray, click-through pill, corner toast, and `Alt+Space` quick bar on the main thread.
pub fn run_ui_loop(sender: UiSender, controller: VoiceController) -> Result<(), String> {
    unsafe {
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        let dpi = (GetDpiForSystem() as i32).max(96);
        let hinstance: HINSTANCE = GetModuleHandleW(None)
            .map_err(|e| format!("GetModuleHandleW failed: {e}"))?
            .into();

        register_window_class(hinstance, w!("KovaTrayHost"), Some(tray_wnd_proc))?;
        register_window_class(hinstance, w!("KovaPillWindow"), Some(default_wnd_proc))?;
        register_window_class(hinstance, w!("KovaToastWindow"), Some(default_wnd_proc))?;
        register_window_class(hinstance, w!("KovaQuickBarWindow"), Some(quickbar_wnd_proc))?;

        let tray_hwnd = CreateWindowExW(
            WS_EX_TOOLWINDOW,
            w!("KovaTrayHost"),
            w!("Kova"),
            WS_POPUP,
            0,
            0,
            0,
            0,
            None,
            None,
            hinstance,
            None,
        )
        .map_err(|e| format!("CreateWindowExW tray host failed: {e}"))?;

        // 100% click-through, non-focus-stealing bottom-center pill.
        let pill_hwnd = CreateWindowExW(
            WS_EX_NOACTIVATE
                | WS_EX_TRANSPARENT
                | WS_EX_TOPMOST
                | WS_EX_TOOLWINDOW
                | WS_EX_LAYERED,
            w!("KovaPillWindow"),
            w!("Kova Pill"),
            WS_POPUP,
            0,
            0,
            1,
            1,
            None,
            None,
            hinstance,
            None,
        )
        .map_err(|e| format!("CreateWindowExW pill failed: {e}"))?;

        // Subtle click-through bottom-right corner toast.
        let toast_hwnd = CreateWindowExW(
            WS_EX_NOACTIVATE
                | WS_EX_TRANSPARENT
                | WS_EX_TOPMOST
                | WS_EX_TOOLWINDOW
                | WS_EX_LAYERED,
            w!("KovaToastWindow"),
            w!("Kova Toast"),
            WS_POPUP,
            0,
            0,
            1,
            1,
            None,
            None,
            hinstance,
            None,
        )
        .map_err(|e| format!("CreateWindowExW toast failed: {e}"))?;

        // Compact bottom-center Alt+Space typed quick bar (hidden until invoked).
        let qb_w = scale(420, dpi);
        let qb_h = scale(48, dpi);
        let quickbar_hwnd = CreateWindowExW(
            WS_EX_TOPMOST | WS_EX_TOOLWINDOW,
            w!("KovaQuickBarWindow"),
            w!("Kova Quick Ask"),
            WS_POPUP,
            0,
            0,
            qb_w,
            qb_h,
            None,
            None,
            hinstance,
            None,
        )
        .map_err(|e| format!("CreateWindowExW quick bar failed: {e}"))?;

        let edit_x = scale(44, dpi);
        let edit_y = scale(13, dpi);
        let edit_w = qb_w - scale(58, dpi);
        let edit_h = scale(22, dpi);
        let quickbar_edit = CreateWindowExW(
            Default::default(),
            w!("EDIT"),
            w!(""),
            WS_CHILD | WS_VISIBLE | windows::Win32::UI::WindowsAndMessaging::WINDOW_STYLE(ES_AUTOHSCROLL as u32),
            edit_x,
            edit_y,
            edit_w,
            edit_h,
            quickbar_hwnd,
            None,
            hinstance,
            None,
        )
        .map_err(|e| format!("CreateWindowExW quick bar edit failed: {e}"))?;

        let font_regular = create_segoe_font(scale(16, dpi), FW_NORMAL.0 as i32);
        let font_bold = create_segoe_font(scale(16, dpi), FW_SEMIBOLD.0 as i32);
        let _ = windows::Win32::UI::WindowsAndMessaging::SendMessageW(
            quickbar_edit,
            windows::Win32::UI::WindowsAndMessaging::WM_SETFONT,
            WPARAM(font_regular.0 as usize),
            LPARAM(1),
        );

        let prev_proc = SetWindowLongPtrW(
            quickbar_edit,
            GWLP_WNDPROC,
            edit_subclass_proc as *const () as isize,
        );
        ORIG_EDIT_PROC.store(prev_proc, Ordering::SeqCst);

        let accent = read_windows_accent_color();
        let tray_icon = create_kova_tray_icon(accent);
        let edit_brush = CreateSolidBrush(COLORREF(BG_CARD.to_colorref()));

        add_tray_icon(tray_hwnd, tray_icon);

        if RegisterHotKey(
            tray_hwnd,
            HOTKEY_ALT_SPACE,
            MOD_ALT | MOD_NOREPEAT,
            VK_SPACE.0 as u32,
        )
        .is_err()
        {
            eprintln!(
                "[kova] Warning: Could not register global hotkey Alt+Space (another app may hold it)."
            );
        }

        let runtime = UiRuntime {
            sender: sender.clone(),
            controller,
            dpi,
            accent,
            tray_hwnd,
            pill_hwnd,
            toast_hwnd,
            quickbar_hwnd,
            quickbar_edit,
            edit_brush,
            font_regular,
            font_bold,
            tray_icon,
            pill_visible: false,
            pill_state: PillState::Listening,
            pill_subtitle: String::new(),
            pill_level: 0.2,
            anim_tick: 0,
        };
        UI_RUNTIME.with(|cell| {
            *cell.borrow_mut() = Some(runtime);
        });
        sender.bind_hwnd(tray_hwnd);

        let mut msg: MSG = zeroed();
        while GetMessageW(&mut msg, None, 0, 0).as_bool() {
            let _ = TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }

        let _ = UnregisterHotKey(tray_hwnd, HOTKEY_ALT_SPACE);
        remove_tray_icon(tray_hwnd);
        UI_RUNTIME.with(|cell| {
            if let Some(rt) = cell.borrow_mut().take() {
                let _ = DestroyIcon(rt.tray_icon);
                let _ = DeleteObject(rt.edit_brush);
                let _ = DeleteObject(rt.font_regular);
                let _ = DeleteObject(rt.font_bold);
            }
        });
        Ok(())
    }
}

unsafe fn register_window_class(
    hinstance: HINSTANCE,
    name: PCWSTR,
    wnd_proc: windows::Win32::UI::WindowsAndMessaging::WNDPROC,
) -> Result<(), String> {
    let wc = WNDCLASSW {
        style: CS_HREDRAW | CS_VREDRAW,
        lpfnWndProc: wnd_proc,
        hInstance: hinstance,
        lpszClassName: name,
        ..Default::default()
    };
    if RegisterClassW(&wc) == 0 {
        return Err("RegisterClassW failed".to_string());
    }
    Ok(())
}

fn scale(px: i32, dpi: i32) -> i32 {
    (px * dpi + 48) / 96
}

unsafe fn create_segoe_font(height: i32, weight: i32) -> HFONT {
    CreateFontW(
        -height,
        0,
        0,
        0,
        weight,
        0,
        0,
        0,
        DEFAULT_CHARSET.0 as u32,
        OUT_DEFAULT_PRECIS.0 as u32,
        CLIP_DEFAULT_PRECIS.0 as u32,
        ANTIALIASED_QUALITY.0 as u32,
        (DEFAULT_PITCH.0 | FF_SWISS.0) as u32,
        w!("Segoe UI"),
    )
}

fn work_area() -> RECT {
    unsafe {
        let mut rc: RECT = zeroed();
        let _ = SystemParametersInfoW(
            SPI_GETWORKAREA,
            0,
            Some((&mut rc as *mut RECT).cast()),
            SYSTEM_PARAMETERS_INFO_UPDATE_FLAGS(0),
        );
        if rc.right <= rc.left || rc.bottom <= rc.top {
            rc.right = 1920;
            rc.bottom = 1040;
        }
        rc
    }
}

unsafe fn add_tray_icon(hwnd: HWND, icon: HICON) {
    let mut nid: NOTIFYICONDATAW = zeroed();
    nid.cbSize = size_of::<NOTIFYICONDATAW>() as u32;
    nid.hWnd = hwnd;
    nid.uID = TRAY_UID;
    nid.uFlags = NIF_ICON | NIF_MESSAGE | NIF_TIP;
    nid.uCallbackMessage = WM_KOVA_TRAY;
    nid.hIcon = icon;
    let tip: Vec<u16> = "Kova\0".encode_utf16().collect();
    nid.szTip[..tip.len()].copy_from_slice(&tip);
    let _ = Shell_NotifyIconW(NIM_ADD, &nid);
}

unsafe fn remove_tray_icon(hwnd: HWND) {
    let mut nid: NOTIFYICONDATAW = zeroed();
    nid.cbSize = size_of::<NOTIFYICONDATAW>() as u32;
    nid.hWnd = hwnd;
    nid.uID = TRAY_UID;
    let _ = Shell_NotifyIconW(NIM_DELETE, &nid);
}

unsafe extern "system" fn tray_wnd_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    match msg {
        WM_KOVA_UI_CMD => {
            process_queued_ui_commands();
            LRESULT(0)
        }
        WM_HOTKEY => {
            if wparam.0 as i32 == HOTKEY_ALT_SPACE {
                open_quick_bar();
            }
            LRESULT(0)
        }
        WM_KOVA_TRAY => {
            let event = (lparam.0 & 0xFFFF) as u32;
            if event == WM_RBUTTONUP || event == WM_LBUTTONUP {
                show_tray_menu(hwnd);
            }
            LRESULT(0)
        }
        WM_COMMAND => {
            let cmd = wparam.0 & 0xFFFF;
            match cmd {
                MENU_QUICK_ASK => open_quick_bar(),
                MENU_TEST_PILL => show_test_pill(),
                MENU_QUIT => {
                    let _ = DestroyWindow(hwnd);
                }
                _ => {}
            }
            LRESULT(0)
        }
        WM_TIMER => {
            match wparam.0 {
                TIMER_PILL_ANIM => tick_pill_animation(),
                TIMER_PILL_AUTOHIDE => hide_pill(),
                TIMER_TOAST_HIDE => hide_toast(),
                _ => {}
            }
            LRESULT(0)
        }
        WM_DESTROY => {
            PostQuitMessage(0);
            LRESULT(0)
        }
        _ => DefWindowProcW(hwnd, msg, wparam, lparam),
    }
}

unsafe fn show_tray_menu(hwnd: HWND) {
    let Ok(menu) = CreatePopupMenu() else {
        return;
    };
    let _ = AppendMenuW(menu, MF_STRING, MENU_QUICK_ASK, w!("Quick Ask (Alt+Space)"));
    let _ = AppendMenuW(menu, MF_STRING, MENU_TEST_PILL, w!("Test Pill"));
    let _ = AppendMenuW(menu, MF_STRING, MENU_QUIT, w!("Quit"));

    let mut pt = POINT::default();
    let _ = GetCursorPos(&mut pt);
    // Required by Win32 so clicking outside the popup menu dismisses it properly.
    let _ = SetForegroundWindow(hwnd);
    let _ = TrackPopupMenu(
        menu,
        TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON,
        pt.x,
        pt.y,
        0,
        hwnd,
        None,
    );
    let _ = DestroyMenu(menu);
}

fn process_queued_ui_commands() {
    let cmds = UI_RUNTIME.with(|cell| {
        cell.borrow()
            .as_ref()
            .map(|rt| rt.sender.drain())
            .unwrap_or_default()
    });

    for cmd in cmds {
        match cmd {
            UiCommand::ShowPill { state, subtitle } => show_pill(state, subtitle, None),
            UiCommand::UpdateLevel(lvl) => {
                UI_RUNTIME.with(|cell| {
                    if let Some(rt) = cell.borrow_mut().as_mut() {
                        rt.pill_level = lvl.clamp(0.05, 1.0);
                    }
                });
            }
            UiCommand::HidePill => hide_pill(),
            UiCommand::ShowToast { title, body } => show_toast(title, body),
        }
    }
}

fn show_test_pill() {
    show_pill(
        PillState::Speaking,
        "Hey — Kova is ready".to_string(),
        Some(3000),
    );
}

fn show_pill(state: PillState, subtitle: String, auto_hide_ms: Option<u32>) {
    // Fullscreen-exclusive guardrail: never render overlay pixels over D3D fullscreen games.
    if is_fullscreen_exclusive() {
        hide_pill();
        return;
    }

    let handles = UI_RUNTIME.with(|cell| {
        let mut borrow = cell.borrow_mut();
        let rt = borrow.as_mut()?;
        rt.accent = read_windows_accent_color();
        rt.pill_state = state;
        rt.pill_subtitle = subtitle;
        rt.pill_visible = true;
        render_pill_layered(rt);
        Some((rt.pill_hwnd, rt.tray_hwnd))
    });

    if let Some((pill_hwnd, tray_hwnd)) = handles {
        unsafe {
            let _ = ShowWindow(pill_hwnd, SW_SHOWNOACTIVATE);
            let _ = SetTimer(tray_hwnd, TIMER_PILL_ANIM, 40, None);
            if let Some(ms) = auto_hide_ms {
                let _ = SetTimer(tray_hwnd, TIMER_PILL_AUTOHIDE, ms, None);
            } else {
                let _ = KillTimer(tray_hwnd, TIMER_PILL_AUTOHIDE);
            }
        }
    }
}

fn tick_pill_animation() {
    let hide_handles = UI_RUNTIME.with(|cell| {
        let mut borrow = cell.borrow_mut();
        let Some(rt) = borrow.as_mut() else {
            return None;
        };
        if !rt.pill_visible {
            return Some((rt.tray_hwnd, None));
        }
        if is_fullscreen_exclusive() {
            rt.pill_visible = false;
            return Some((rt.tray_hwnd, Some(rt.pill_hwnd)));
        }
        rt.anim_tick = rt.anim_tick.wrapping_add(1);
        render_pill_layered(rt);
        None
    });

    if let Some((tray_hwnd, maybe_pill)) = hide_handles {
        unsafe {
            let _ = KillTimer(tray_hwnd, TIMER_PILL_ANIM);
            if let Some(pill_hwnd) = maybe_pill {
                let _ = ShowWindow(pill_hwnd, SW_HIDE);
            }
        }
    }
}

fn hide_pill() {
    let handles = UI_RUNTIME.with(|cell| {
        let mut borrow = cell.borrow_mut();
        let rt = borrow.as_mut()?;
        rt.pill_visible = false;
        Some((rt.tray_hwnd, rt.pill_hwnd))
    });
    if let Some((tray_hwnd, pill_hwnd)) = handles {
        unsafe {
            let _ = KillTimer(tray_hwnd, TIMER_PILL_ANIM);
            let _ = KillTimer(tray_hwnd, TIMER_PILL_AUTOHIDE);
            let _ = ShowWindow(pill_hwnd, SW_HIDE);
        }
    }
}

fn show_toast(title: String, body: String) {
    // Automatically suppress incoming desktop toasts during fullscreen-exclusive games.
    if is_fullscreen_exclusive() {
        return;
    }
    let handles = UI_RUNTIME.with(|cell| {
        let mut borrow = cell.borrow_mut();
        let rt = borrow.as_mut()?;
        rt.accent = read_windows_accent_color();
        render_toast_layered(rt, &title, &body);
        Some((rt.toast_hwnd, rt.tray_hwnd))
    });
    if let Some((toast_hwnd, tray_hwnd)) = handles {
        unsafe {
            let _ = ShowWindow(toast_hwnd, SW_SHOWNOACTIVATE);
            let _ = SetTimer(tray_hwnd, TIMER_TOAST_HIDE, TOAST_DURATION_MS, None);
        }
    }
}

fn hide_toast() {
    let handles = UI_RUNTIME.with(|cell| {
        let borrow = cell.borrow();
        let rt = borrow.as_ref()?;
        Some((rt.tray_hwnd, rt.toast_hwnd))
    });
    if let Some((tray_hwnd, toast_hwnd)) = handles {
        unsafe {
            let _ = KillTimer(tray_hwnd, TIMER_TOAST_HIDE);
            let _ = ShowWindow(toast_hwnd, SW_HIDE);
        }
    }
}

fn open_quick_bar() {
    let handles = UI_RUNTIME.with(|cell| {
        let mut borrow = cell.borrow_mut();
        let rt = borrow.as_mut()?;
        rt.accent = read_windows_accent_color();
        Some((rt.quickbar_hwnd, rt.quickbar_edit, rt.dpi))
    });
    let Some((quickbar_hwnd, quickbar_edit, dpi)) = handles else {
        return;
    };

    let work = work_area();
    let w = scale(420, dpi);
    let h = scale(48, dpi);
    let x = work.left + ((work.right - work.left) - w) / 2;
    let y = work.bottom - h - scale(18, dpi);

    unsafe {
        let _ = SetWindowTextW(quickbar_edit, w!(""));
        let _ = SetWindowPos(quickbar_hwnd, HWND_TOPMOST, x, y, w, h, Default::default());
        let _ = InvalidateRect(quickbar_hwnd, None, true);
        let _ = ShowWindow(quickbar_hwnd, SW_SHOW);
        let _ = SetForegroundWindow(quickbar_hwnd);
        let _ = SetFocus(quickbar_edit);
    }
}

fn hide_quick_bar() {
    let hwnd = UI_RUNTIME.with(|cell| cell.borrow().as_ref().map(|rt| rt.quickbar_hwnd));
    if let Some(quickbar_hwnd) = hwnd {
        unsafe {
            let _ = ShowWindow(quickbar_hwnd, SW_HIDE);
        }
    }
}

unsafe extern "system" fn quickbar_wnd_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    match msg {
        WM_ACTIVATE => {
            if (wparam.0 & 0xFFFF) as u32 == WA_INACTIVE {
                let _ = ShowWindow(hwnd, SW_HIDE);
            }
            LRESULT(0)
        }
        WM_CTLCOLOREDIT => {
            let hdc = HDC(wparam.0 as *mut _);
            SetTextColor(hdc, COLORREF(TEXT_PRIMARY.to_colorref()));
            SetBkColor(hdc, COLORREF(BG_CARD.to_colorref()));
            let brush = UI_RUNTIME.with(|cell| cell.borrow().as_ref().map(|rt| rt.edit_brush));
            if let Some(edit_brush) = brush {
                return LRESULT(edit_brush.0 as isize);
            }
            DefWindowProcW(hwnd, msg, wparam, lparam)
        }
        WM_PAINT => {
            let mut ps: PAINTSTRUCT = zeroed();
            let hdc = BeginPaint(hwnd, &mut ps);
            let paint_info =
                UI_RUNTIME.with(|cell| cell.borrow().as_ref().map(|rt| (rt.dpi, rt.accent)));
            if let Some((dpi, accent)) = paint_info {
                paint_quickbar(hdc, dpi, accent);
            }
            let _ = EndPaint(hwnd, &ps);
            LRESULT(0)
        }
        _ => DefWindowProcW(hwnd, msg, wparam, lparam),
    }
}

unsafe fn paint_quickbar(hdc: HDC, dpi: i32, accent: Rgb) {
    let w = scale(420, dpi);
    let h = scale(48, dpi);

    // Solid dark charcoal outer surface (#141414) + live Windows Accent Color 1px focus border.
    let bg_brush = CreateSolidBrush(COLORREF(BG_SURFACE.to_colorref()));
    let outer_rc = RECT {
        left: 0,
        top: 0,
        right: w,
        bottom: h,
    };
    let _ = FillRect(hdc, &outer_rc, bg_brush);
    let _ = DeleteObject(bg_brush);

    let accent_pen = CreatePen(PS_SOLID, 1, COLORREF(accent.to_colorref()));
    let card_brush = CreateSolidBrush(COLORREF(BG_SURFACE.to_colorref()));
    let old_pen = SelectObject(hdc, accent_pen);
    let old_brush = SelectObject(hdc, card_brush);
    let _ = Rectangle(hdc, 0, 0, w, h);
    SelectObject(hdc, old_pen);
    SelectObject(hdc, old_brush);
    let _ = DeleteObject(accent_pen);
    let _ = DeleteObject(card_brush);

    // Inner input card (#1C1C1C) with crisp 1px #2C2C2C border.
    let inner_pen = CreatePen(PS_SOLID, 1, COLORREF(BORDER_SUBTLE.to_colorref()));
    let inner_brush = CreateSolidBrush(COLORREF(BG_CARD.to_colorref()));
    let old_pen2 = SelectObject(hdc, inner_pen);
    let old_brush2 = SelectObject(hdc, inner_brush);
    let _ = Rectangle(
        hdc,
        scale(38, dpi),
        scale(8, dpi),
        w - scale(10, dpi),
        h - scale(8, dpi),
    );
    SelectObject(hdc, old_pen2);
    SelectObject(hdc, old_brush2);
    let _ = DeleteObject(inner_pen);
    let _ = DeleteObject(inner_brush);

    // Left geometric accent bar indicator.
    let bar_brush = CreateSolidBrush(COLORREF(accent.to_colorref()));
    let bar_rc = RECT {
        left: scale(15, dpi),
        top: scale(14, dpi),
        right: scale(20, dpi),
        bottom: h - scale(14, dpi),
    };
    let _ = FillRect(hdc, &bar_rc, bar_brush);
    let _ = DeleteObject(bar_brush);

    let mark_brush = CreateSolidBrush(COLORREF(TEXT_PRIMARY.to_colorref()));
    let mark_rc = RECT {
        left: scale(23, dpi),
        top: scale(18, dpi),
        right: scale(28, dpi),
        bottom: h - scale(18, dpi),
    };
    let _ = FillRect(hdc, &mark_rc, mark_brush);
    let _ = DeleteObject(mark_brush);
}

unsafe extern "system" fn edit_subclass_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    match msg {
        WM_KEYDOWN => {
            let vk = wparam.0 as u16;
            if vk == VK_RETURN.0 {
                let text = read_edit_text(hwnd);
                let _ = SetWindowTextW(hwnd, w!(""));
                hide_quick_bar();
                let ctrl = UI_RUNTIME.with(|cell| {
                    cell.borrow().as_ref().map(|rt| rt.controller.clone())
                });
                if let Some(controller) = ctrl {
                    controller.submit_text_async(text);
                }
                return LRESULT(0);
            }
            if vk == VK_ESCAPE.0 {
                let _ = SetWindowTextW(hwnd, w!(""));
                hide_quick_bar();
                return LRESULT(0);
            }
        }
        WM_CHAR => {
            // Suppress beep on Enter / Escape in single-line EDIT control.
            if wparam.0 == 0x0D || wparam.0 == 0x1B {
                return LRESULT(0);
            }
        }
        _ => {}
    }

    let orig = ORIG_EDIT_PROC.load(Ordering::SeqCst);
    if orig != 0 {
        let proc: unsafe extern "system" fn(HWND, u32, WPARAM, LPARAM) -> LRESULT =
            std::mem::transmute(orig);
        return CallWindowProcW(Some(proc), hwnd, msg, wparam, lparam);
    }
    DefWindowProcW(hwnd, msg, wparam, lparam)
}

unsafe fn read_edit_text(hwnd: HWND) -> String {
    let len = GetWindowTextLengthW(hwnd);
    if len <= 0 {
        return String::new();
    }
    let mut buf = vec![0u16; (len + 1) as usize];
    let copied = GetWindowTextW(hwnd, &mut buf);
    String::from_utf16_lossy(&buf[..copied as usize])
}

/// Render solid dark charcoal bottom-center floating pill via 32-bit DIB + `UpdateLayeredWindow`.
fn render_pill_layered(rt: &UiRuntime) {
    let dpi = rt.dpi;
    let char_px = scale(8, dpi);
    let desired_w = scale(120, dpi) + (rt.pill_subtitle.chars().count() as i32) * char_px;
    let w = desired_w.clamp(scale(220, dpi), scale(520, dpi));
    let h = scale(48, dpi);
    let radius = h as f32 * 0.5;

    let work = work_area();
    let x = work.left + ((work.right - work.left) - w) / 2;
    let y = work.bottom - h - scale(14, dpi);

    with_layered_dib(rt.pill_hwnd, x, y, w, h, |hdc, pixels| {
        draw_rounded_surface(pixels, w, h, radius, BG_SURFACE, BORDER_SUBTLE);
        // Subtle geometric Kova mark on left.
        draw_kova_mark(pixels, w, h, scale(18, dpi), h / 2, scale(14, dpi), rt.accent);

        // Live Windows Accent Color waveform bars.
        let bars_x = scale(42, dpi);
        let bar_w = scale(3, dpi).max(2);
        let bar_gap = scale(3, dpi).max(2);
        let max_bar_h = scale(18, dpi);
        let phase = rt.anim_tick as f32 * 0.25;
        for i in 0..4 {
            let amp = match rt.pill_state {
                PillState::Listening => {
                    let wave = (phase + i as f32 * 1.1).sin().abs();
                    (0.25 + rt.pill_level * 0.75 * (0.5 + 0.5 * wave)).clamp(0.2, 1.0)
                }
                PillState::Thinking => {
                    let wave = ((phase * 0.8 + i as f32 * 0.9).sin() * 0.5 + 0.5).clamp(0.2, 0.75);
                    wave
                }
                PillState::Speaking => {
                    let wave = ((phase * 1.3 + i as f32 * 1.4).sin().abs()).clamp(0.3, 1.0);
                    wave
                }
                PillState::Done => 0.35,
            };
            let bh = ((max_bar_h as f32 * amp) as i32).max(scale(4, dpi));
            let bx = bars_x + i * (bar_w + bar_gap);
            let by = (h - bh) / 2;
            fill_rect_px(pixels, w, h, bx, by, bar_w, bh, rt.accent);
        }

        // Snapshot which pixels are solidly opaque before GDI text overwrites alpha with 0.
        let opaque_mask: Vec<bool> = pixels.iter().map(|&p| (p >> 24) == 0xFF).collect();

        unsafe {
            let old_font = SelectObject(hdc, rt.font_regular);
            SetBkMode(hdc, TRANSPARENT);
            SetTextColor(hdc, COLORREF(TEXT_PRIMARY.to_colorref()));
            let mut text_rc = RECT {
                left: scale(74, dpi),
                top: 0,
                right: w - scale(18, dpi),
                bottom: h,
            };
            let mut wide: Vec<u16> = rt.pill_subtitle.encode_utf16().collect();
            let _ = DrawTextW(
                hdc,
                &mut wide,
                &mut text_rc,
                DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX,
            );
            SelectObject(hdc, old_font);
        }

        for (px, &was_opaque) in pixels.iter_mut().zip(opaque_mask.iter()) {
            if was_opaque {
                *px |= 0xFF00_0000;
            }
        }
    });
}

/// Render solid dark charcoal bottom-right corner toast via 32-bit DIB + `UpdateLayeredWindow`.
fn render_toast_layered(rt: &UiRuntime, title: &str, body: &str) {
    let dpi = rt.dpi;
    let w = scale(320, dpi);
    let h = scale(76, dpi);
    let radius = scale(12, dpi) as f32;

    let work = work_area();
    let x = work.right - w - scale(16, dpi);
    let y = work.bottom - h - scale(16, dpi);

    with_layered_dib(rt.toast_hwnd, x, y, w, h, |hdc, pixels| {
        draw_rounded_surface(pixels, w, h, radius, BG_SURFACE, BORDER_SUBTLE);
        // Subtle live Windows Accent Color left bar.
        fill_rect_px(
            pixels,
            w,
            h,
            scale(10, dpi),
            scale(14, dpi),
            scale(3, dpi).max(2),
            h - scale(28, dpi),
            rt.accent,
        );

        let opaque_mask: Vec<bool> = pixels.iter().map(|&p| (p >> 24) == 0xFF).collect();

        unsafe {
            SetBkMode(hdc, TRANSPARENT);
            let old_font = SelectObject(hdc, rt.font_bold);
            SetTextColor(hdc, COLORREF(TEXT_PRIMARY.to_colorref()));
            let mut title_rc = RECT {
                left: scale(22, dpi),
                top: scale(12, dpi),
                right: w - scale(14, dpi),
                bottom: scale(34, dpi),
            };
            let mut wide_title: Vec<u16> = title.encode_utf16().collect();
            let _ = DrawTextW(
                hdc,
                &mut wide_title,
                &mut title_rc,
                DT_LEFT | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX,
            );

            SelectObject(hdc, rt.font_regular);
            SetTextColor(hdc, COLORREF(TEXT_MUTED.to_colorref()));
            let mut body_rc = RECT {
                left: scale(22, dpi),
                top: scale(35, dpi),
                right: w - scale(14, dpi),
                bottom: h - scale(10, dpi),
            };
            let mut wide_body: Vec<u16> = body.encode_utf16().collect();
            let _ = DrawTextW(
                hdc,
                &mut wide_body,
                &mut body_rc,
                DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS | DT_NOPREFIX,
            );
            SelectObject(hdc, old_font);
        }

        for (px, &was_opaque) in pixels.iter_mut().zip(opaque_mask.iter()) {
            if was_opaque {
                *px |= 0xFF00_0000;
            }
        }
    });
}

fn with_layered_dib<F>(hwnd: HWND, x: i32, y: i32, w: i32, h: i32, draw: F)
where
    F: FnOnce(HDC, &mut [u32]),
{
    unsafe {
        let screen_dc = GetDC(None);
        let mem_dc = CreateCompatibleDC(screen_dc);

        let bmi = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: w,
                biHeight: -h, // top-down DIB
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB.0,
                ..Default::default()
            },
            ..Default::default()
        };

        let mut bits: *mut std::ffi::c_void = ptr::null_mut();
        let Ok(bmp): Result<HBITMAP, _> =
            CreateDIBSection(mem_dc, &bmi, DIB_RGB_COLORS, &mut bits, None, 0)
        else {
            let _ = DeleteDC(mem_dc);
            let _ = ReleaseDC(None, screen_dc);
            return;
        };

        let old_bmp = SelectObject(mem_dc, bmp);
        let pixel_count = (w * h) as usize;
        let pixels = std::slice::from_raw_parts_mut(bits as *mut u32, pixel_count);
        pixels.fill(0);

        draw(mem_dc, pixels);

        let pt_dst = POINT { x, y };
        let size = SIZE { cx: w, cy: h };
        let pt_src = POINT { x: 0, y: 0 };
        let blend = BLENDFUNCTION {
            BlendOp: AC_SRC_OVER as u8,
            BlendFlags: 0,
            SourceConstantAlpha: 255,
            AlphaFormat: AC_SRC_ALPHA as u8,
        };

        let _ = SetWindowPos(
            hwnd,
            HWND_TOPMOST,
            x,
            y,
            w,
            h,
            SWP_NOACTIVATE | SWP_NOSIZE | SWP_NOZORDER,
        );
        let _ = UpdateLayeredWindow(
            hwnd,
            screen_dc,
            Some(&pt_dst),
            Some(&size),
            mem_dc,
            Some(&pt_src),
            COLORREF(0),
            Some(&blend),
            ULW_ALPHA,
        );

        SelectObject(mem_dc, old_bmp);
        let _ = DeleteObject(bmp);
        let _ = DeleteDC(mem_dc);
        let _ = ReleaseDC(None, screen_dc);
    }
}

/// Anti-aliased solid rounded rectangle with crisp 1px border (no blur/glass).
fn draw_rounded_surface(
    pixels: &mut [u32],
    w: i32,
    h: i32,
    radius: f32,
    fill: Rgb,
    border: Rgb,
) {
    let half_w = w as f32 * 0.5;
    let half_h = h as f32 * 0.5;
    let r = radius.min(half_w).min(half_h);
    let bx = half_w - r;
    let by = half_h - r;

    for py in 0..h {
        for px in 0..w {
            let dx = ((px as f32 + 0.5) - half_w).abs() - bx;
            let dy = ((py as f32 + 0.5) - half_h).abs() - by;
            let dist = dx.max(0.0).hypot(dy.max(0.0)) + dx.max(dy).min(0.0) - r;

            if dist <= 0.5 {
                let coverage = (0.5 - dist).clamp(0.0, 1.0);
                let alpha = (coverage * 255.0).round() as u8;
                let color = if dist >= -1.2 { border } else { fill };
                pixels[(py * w + px) as usize] = color.to_bgra_premul(alpha);
            }
        }
    }
}

fn fill_rect_px(pixels: &mut [u32], w: i32, h: i32, x: i32, y: i32, rw: i32, rh: i32, c: Rgb) {
    let px_val = c.to_bgra_premul(255);
    let x0 = x.max(0);
    let y0 = y.max(0);
    let x1 = (x + rw).min(w);
    let y1 = (y + rh).min(h);
    for py in y0..y1 {
        for px in x0..x1 {
            pixels[(py * w + px) as usize] = px_val;
        }
    }
}

/// Draw crisp geometric Kova "K" mark (vertical stem + accent-tipped chevron).
fn draw_kova_mark(pixels: &mut [u32], w: i32, h: i32, cx: i32, cy: i32, size: i32, accent: Rgb) {
    let half = size / 2;
    let stroke = (size / 5).max(2);
    let left = cx - half;
    let top = cy - half;
    // Vertical stem
    fill_rect_px(pixels, w, h, left, top, stroke, size, TEXT_PRIMARY);
    // Upper & lower geometric diagonals
    for i in 0..=half {
        let px = left + stroke + i;
        let py_up = cy - i;
        let py_dn = cy + i;
        let color = if i >= half - 2 { accent } else { TEXT_PRIMARY };
        fill_rect_px(pixels, w, h, px, py_up - stroke / 2, stroke, stroke, color);
        fill_rect_px(pixels, w, h, px, py_dn - stroke / 2, stroke, stroke, TEXT_PRIMARY);
    }
}

/// Create a 32x32 geometric Kova tray icon purely in code (zero external `.ico` file).
unsafe fn create_kova_tray_icon(accent: Rgb) -> HICON {
    let size = 32i32;
    let screen_dc = GetDC(None);
    let bmi = BITMAPINFO {
        bmiHeader: BITMAPINFOHEADER {
            biSize: size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: size,
            biHeight: -size,
            biPlanes: 1,
            biBitCount: 32,
            biCompression: BI_RGB.0,
            ..Default::default()
        },
        ..Default::default()
    };

    let mut bits: *mut std::ffi::c_void = ptr::null_mut();
    let color_bmp = CreateDIBSection(screen_dc, &bmi, DIB_RGB_COLORS, &mut bits, None, 0)
        .expect("CreateDIBSection for tray icon failed");
    let pixels = std::slice::from_raw_parts_mut(bits as *mut u32, (size * size) as usize);
    pixels.fill(0);

    draw_rounded_surface(pixels, size, size, 7.0, BG_SURFACE, BORDER_SUBTLE);
    draw_kova_mark(pixels, size, size, 16, 16, 16, accent);

    let mask_bmp = windows::Win32::Graphics::Gdi::CreateBitmap(size, size, 1, 1, None);
    let icon_info = ICONINFO {
        fIcon: true.into(),
        xHotspot: 0,
        yHotspot: 0,
        hbmMask: mask_bmp,
        hbmColor: color_bmp,
    };
    let hicon = CreateIconIndirect(&icon_info).expect("CreateIconIndirect failed");

    let _ = DeleteObject(color_bmp);
    let _ = DeleteObject(mask_bmp);
    let _ = ReleaseDC(None, screen_dc);
    hicon
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dpi_scaling_is_accurate() {
        assert_eq!(scale(48, 96), 48);
        assert_eq!(scale(48, 144), 72);
        assert_eq!(scale(48, 192), 96);
    }

    #[test]
    fn rounded_surface_has_transparent_corner_and_opaque_center() {
        let (w, h) = (64, 32);
        let mut pixels = vec![0u32; (w * h) as usize];
        draw_rounded_surface(&mut pixels, w, h, 16.0, BG_SURFACE, BORDER_SUBTLE);
        // Top-left corner outside pill radius is fully transparent.
        assert_eq!(pixels[0] >> 24, 0);
        // Center pixel is fully opaque solid #141414.
        let center = pixels[((h / 2) * w + (w / 2)) as usize];
        assert_eq!(center, BG_SURFACE.to_bgra_premul(255));
    }
}
