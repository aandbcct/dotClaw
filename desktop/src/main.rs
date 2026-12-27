#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
//! Windows 单实例入口，业务操作留在现有工作区。

mod service;

use service::Service;
use std::{env, fs, sync::Mutex};
use tauri::{
    ipc::{InvokeBody, Request},
    menu::{Menu, MenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    webview::NewWindowResponse,
    AppHandle, Emitter, Manager, RunEvent, Url, WebviewWindowBuilder, WindowEvent,
};
use tauri_plugin_autostart::ManagerExt;
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};
use tauri_plugin_opener::OpenerExt;
use tauri_plugin_updater::UpdaterExt;

const SHORTCUT: &str = "Ctrl+Alt+Space";
const UPDATE_URL: Option<&str> = option_env!("DOTCLAW_UPDATE_URL");
const UPDATE_KEY: Option<&str> = option_env!("DOTCLAW_UPDATE_PUBKEY");

/// 页面未初始化时保留最后一次用户导航意图，不缓存任何业务正文。
#[derive(Default)]
struct Activation(Mutex<Option<String>>);

fn notification_action(arg: &str) -> Option<String> {
    let number = arg.strip_prefix("dotclaw://notification/")?;
    if !number.bytes().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let id: u64 = number.parse().ok()?;
    (1..=9_007_199_254_740_991)
        .contains(&id)
        .then(|| format!("notification:{id}"))
}

fn show(app: &AppHandle, action: Option<String>) -> tauri::Result<()> {
    if let Some(action) = action {
        *app.state::<Activation>().0.lock().unwrap() = Some(action);
        app.emit("desktop-wake", ())?;
    }
    if let Some(window) = app.get_webview_window("main") {
        window.unminimize()?;
        window.show()?;
        window.set_focus()?;
    }
    Ok(())
}

fn report(app: &AppHandle, error: impl ToString) {
    app.dialog()
        .message(error.to_string())
        .title("dotClaw")
        .kind(MessageDialogKind::Error)
        .show(|_| {});
}

fn activate(app: &AppHandle, action: Option<String>) {
    if let Err(error) = show(app, action) {
        report(app, error);
    }
}

#[tauri::command]
fn take_action(app: AppHandle) -> Option<String> {
    app.state::<Activation>().0.lock().unwrap().take()
}

#[tauri::command]
fn show_window(app: AppHandle) -> Result<(), String> {
    show(&app, None).map_err(|err| err.to_string())
}

#[tauri::command]
fn login_start(app: AppHandle, enabled: Option<bool>) -> Result<bool, String> {
    let manager = app.autolaunch();
    if let Some(enabled) = enabled {
        if enabled {
            manager.enable()
        } else {
            manager.disable()
        }
        .map_err(|err| err.to_string())?;
    }
    manager.is_enabled().map_err(|err| err.to_string())
}

#[tauri::command]
fn shortcut_available(app: AppHandle) -> bool {
    app.global_shortcut().is_registered(SHORTCUT)
}

#[tauri::command]
async fn choose_workspace(app: AppHandle) -> Result<Option<String>, String> {
    app.dialog()
        .file()
        .set_title("选择允许 dotClaw 使用的工作目录")
        .blocking_pick_folder()
        .map(|file| {
            file.into_path()
                .map(|p| p.to_string_lossy().into_owned())
                .map_err(|err| err.to_string())
        })
        .transpose()
}

#[tauri::command]
async fn open_link(app: AppHandle, address: Url) -> Result<(), String> {
    if !matches!(address.scheme(), "http" | "https") || address.host_str().is_none() {
        return Err("仅允许在浏览器打开网页链接。".into());
    }
    app.opener()
        .open_url(address.as_str(), None::<&str>)
        .map_err(|err| err.to_string())
}

/// 只写入用户通过窗口选定的位置；页面不能直接提供目标路径。
#[tauri::command]
async fn save_file(app: AppHandle, request: Request<'_>) -> Result<(), String> {
    let InvokeBody::Raw(bytes) = request.body() else {
        return Err("下载内容无效。".into());
    };
    let name = request
        .headers()
        .get("x-filename")
        .and_then(|v| v.to_str().ok())
        .ok_or("缺少文件名")?;
    let name = percent_encoding::percent_decode_str(name)
        .decode_utf8()
        .map_err(|err| err.to_string())?;
    let name = name.replace(['/', '\\', ':', '*', '?', '"', '<', '>', '|'], "_");
    let Some(target) = app.dialog().file().set_file_name(name).blocking_save_file() else {
        return Ok(());
    };
    let path = target.into_path().map_err(|err| err.to_string())?;
    fs::write(&path, bytes).map_err(|err| format!("文件保存失败。{err}"))?;
    if app
        .dialog()
        .message("文件已保存。是否在资源管理器中显示？")
        .title("dotClaw")
        .buttons(MessageDialogButtons::OkCancel)
        .blocking_show()
    {
        app.opener()
            .reveal_item_in_dir(path)
            .map_err(|err| err.to_string())?;
    }
    Ok(())
}

#[tauri::command]
fn updates_enabled() -> bool {
    UPDATE_URL.is_some() && UPDATE_KEY.is_some()
}

/// 发行渠道和公钥只能由构建者指定，先验签再停止服务。
#[tauri::command]
async fn check_update(app: AppHandle) -> Result<String, String> {
    let url =
        Url::parse(UPDATE_URL.ok_or("当前构建未配置更新渠道。")?).map_err(|err| err.to_string())?;
    if url.scheme() != "https" {
        return Err("更新地址必须使用 HTTPS。".into());
    }
    let updater = app
        .updater_builder()
        .pubkey(UPDATE_KEY.ok_or("缺少更新公钥。")?)
        .endpoints(vec![url])
        .map_err(|err| err.to_string())?
        .build()
        .map_err(|err| err.to_string())?;
    let Some(update) = updater.check().await.map_err(|err| err.to_string())? else {
        return Ok("已是最新版本。".into());
    };
    if update.download_url.scheme() != "https" {
        return Err("安装包地址必须使用 HTTPS。".into());
    }
    if !app
        .dialog()
        .message("安装会退出客户端并停止本机托管服务。请先处理正在运行的任务。")
        .title(format!("安装 dotClaw {}？", update.version))
        .buttons(MessageDialogButtons::OkCancel)
        .blocking_show()
    {
        return Ok("已推迟更新。".into());
    }
    let bytes = update
        .download(|_, _| {}, || {})
        .await
        .map_err(|err| err.to_string())?;
    app.state::<Service>().install_update(|| {
        update
            .install(bytes)
            .map_err(|err| format!("安装失败，请重新打开客户端。{err}"))
    })?;
    Ok("正在安装更新。".into())
}

fn request_exit(app: &AppHandle) {
    let handle = app.clone();
    app.dialog()
        .message("退出将停止本机托管的助理、提醒和后台执行。外部服务不受影响。")
        .title("退出 dotClaw？")
        .buttons(MessageDialogButtons::OkCancel)
        .show(move |confirmed| {
            if !confirmed {
                return;
            }
            tauri::async_runtime::spawn_blocking(move || {
                if let Err(error) = handle.state::<Service>().shutdown() {
                    handle
                        .dialog()
                        .message(error)
                        .title("dotClaw")
                        .blocking_show();
                }
                handle.exit(0);
            });
        });
}

#[tauri::command]
fn quit(app: AppHandle) {
    request_exit(&app);
}

fn setup(app: &mut tauri::App) -> Result<(), Box<dyn std::error::Error>> {
    let config = &app.config().app.windows[0];
    let builder = WebviewWindowBuilder::from_config(app, config)?;
    // 调试版的页面存储和业务目录均隔离在构建目录内，不读取已安装用户的会话。
    #[cfg(debug_assertions)]
    let builder = builder.data_directory(app.path().resource_dir()?.join("debug-webview"));
    let window = builder
        .on_navigation(|url| url.origin().ascii_serialization() == "http://tauri.localhost")
        .on_new_window(|_, _| NewWindowResponse::Deny)
        .build()?;
    let open = MenuItem::with_id(app, "open", "打开 dotClaw", true, None::<&str>)?;
    let ask = MenuItem::with_id(app, "assistant", "询问个人助理", true, None::<&str>)?;
    let inbox = MenuItem::with_id(app, "notifications", "查看通知", true, None::<&str>)?;
    let settings = MenuItem::with_id(app, "settings", "连接与桌面设置", true, None::<&str>)?;
    let exit = MenuItem::with_id(app, "quit", "退出 dotClaw", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&open, &ask, &inbox, &settings, &exit])?;
    TrayIconBuilder::new()
        .icon(app.default_window_icon().unwrap().clone())
        .tooltip("dotClaw")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "quit" => request_exit(app),
            "open" => activate(app, None),
            action => activate(app, Some(action.to_owned())),
        })
        .on_tray_icon_event(|icon, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                activate(icon.app_handle(), None);
            }
        })
        .build(app)?;
    if let Err(error) = app
        .global_shortcut()
        .on_shortcut(SHORTCUT, |app, _, event| {
            if event.state == ShortcutState::Pressed {
                activate(app, Some("assistant".into()));
            }
        })
    {
        // 冲突只禁用快捷键；设置页通过 is_registered 反映实际注册结果。
        eprintln!("快捷键注册失败：{error}");
    }
    let args: Vec<_> = env::args().skip(1).collect();
    if let Some(action) = args.iter().find_map(|arg| notification_action(arg)) {
        *app.state::<Activation>().0.lock().unwrap() = Some(action);
    }
    if args != ["--background"] {
        window.show()?;
    }
    Ok(())
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, args, _| {
            activate(
                app,
                args.iter().skip(1).find_map(|arg| notification_action(arg)),
            );
        }))
        .plugin(tauri_plugin_deep_link::init())
        .plugin(tauri_plugin_global_shortcut::Builder::new().build())
        .plugin(tauri_plugin_dialog::init())
        .plugin(
            tauri_plugin_opener::Builder::new()
                .open_js_links_on_click(false)
                .build(),
        )
        .plugin(
            tauri_plugin_autostart::Builder::new()
                .arg("--background")
                .build(),
        )
        .plugin(tauri_plugin_updater::Builder::new().build())
        .manage(Service::default())
        .manage(Activation::default())
        .setup(setup)
        .invoke_handler(tauri::generate_handler![
            service::connect,
            service::service_alive,
            take_action,
            show_window,
            quit,
            login_start,
            shortcut_available,
            choose_workspace,
            open_link,
            save_file,
            updates_enabled,
            check_update
        ])
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                if let Err(error) = window.hide() {
                    report(window.app_handle(), error);
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("桌面应用启动失败")
        .run(|app, event| {
            if let RunEvent::Exit = event {
                if let Err(error) = app.state::<Service>().shutdown() {
                    eprintln!("服务停机失败：{error}");
                }
            }
        });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn activation_only_accepts_exact_positive_notification_ids() {
        assert_eq!(
            notification_action("dotclaw://notification/23").as_deref(),
            Some("notification:23")
        );
        for url in [
            "http://127.0.0.1",
            "dotclaw://notification/0",
            "dotclaw://notification/-1",
            "dotclaw://notification/1?approve=yes",
            "dotclaw://notification/2/3",
            "dotclaw://notification/9007199254740992",
            "dotclaw://run/1",
        ] {
            assert_eq!(notification_action(url), None);
        }
    }
}
