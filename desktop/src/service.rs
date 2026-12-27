//! 桌面只拥有自己创建的进程。业务库、模型密钥和外部服务全由管道另一端管理。

use serde::{Deserialize, Serialize};
use serde_json::json;
use std::{
    io::{self, BufRead, BufReader, Write},
    mem::size_of,
    os::windows::{
        io::{AsRawHandle, FromRawHandle, OwnedHandle},
        process::CommandExt,
    },
    path::Path,
    process::{Child, Command, Stdio},
    ptr::null,
    sync::{mpsc, Mutex},
    thread,
    time::{Duration, Instant},
};
use tauri::{AppHandle, Manager};
use windows_sys::Win32::System::{
    JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    },
    Threading::CREATE_NO_WINDOW,
};

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Connection {
    mode: String,
    endpoint: String,
    model: String,
    vision: bool,
    transcription: String,
    embedding: String,
    workspace: String,
    notifications: bool,
    secret: String,
    reuse_secret: bool,
}

#[derive(Clone, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "lowercase")]
enum Phase {
    Ready,
    Setup,
    Error,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct Settings {
    mode: String,
    endpoint: String,
    model: String,
    vision: bool,
    transcription: String,
    embedding: String,
    workspace: String,
    notifications: bool,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Reply {
    state: Phase,
    settings: Option<Settings>,
    has_secret: bool,
    scope: String,
    port: u16,
    token: String,
    message: String,
    workspace: String,
}

struct Running {
    child: Child,
    // 句柄只归父进程，意外退出时内核自动回收受管进程树。
    _job: OwnedHandle,
    reply: Reply,
}

#[derive(Default)]
pub struct Service(Mutex<Option<Running>>);

fn contain(child: &Child) -> io::Result<OwnedHandle> {
    // 句柄从成功的创建调用取得，信息结构按 Win32 规定初始化，所有指针仅在调用期使用。
    unsafe {
        let raw = CreateJobObjectW(null(), null());
        if raw.is_null() {
            return Err(io::Error::last_os_error());
        }
        let job = OwnedHandle::from_raw_handle(raw);
        let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if SetInformationJobObject(
            raw,
            JobObjectExtendedLimitInformation,
            std::ptr::from_ref(&limits).cast(),
            size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        ) == 0
            || AssignProcessToJobObject(raw, child.as_raw_handle()) == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(job)
    }
}

fn stop(slot: &mut Option<Running>, update: bool) -> Result<(), String> {
    if let Some(mut running) = slot.take() {
        if update {
            running
                .child
                .stdin
                .as_mut()
                .unwrap()
                .write_all(b"U")
                .map_err(|err| format!("无法请求升级备份，已中止更新。{err}"))?;
        }
        drop(running.child.stdin.take());
        let timeout = if update { 180 } else { 25 };
        let start = Instant::now();
        loop {
            if let Some(status) = running.child.try_wait().map_err(|err| err.to_string())? {
                return if status.success() {
                    Ok(())
                } else if update {
                    Err("停机或数据备份失败，已中止更新。请检查数据目录和磁盘空间。".into())
                } else {
                    Err("服务未正常关闭，重新打开后请核对任务状态。".into())
                };
            }
            if start.elapsed() >= Duration::from_secs(timeout) {
                return Err(format!(
                    "服务在 {timeout} 秒内未完成停机，已回收受管进程。请核对未完成的工作。"
                ));
            }
            thread::sleep(Duration::from_millis(80));
        }
    }
    Ok(())
}

impl Service {
    pub fn shutdown(&self) -> Result<(), String> {
        stop(&mut self.0.lock().unwrap(), false)
    }

    pub fn install_update(
        &self,
        install: impl FnOnce() -> Result<(), String>,
    ) -> Result<(), String> {
        // 更新期间不允许页面恢复进程。安装器成功启动后会直接退出客户端。
        let mut slot = self.0.lock().unwrap();
        if slot.is_none() {
            return Err("服务已经停止，请重新连接后更新。".into());
        }
        stop(&mut slot, true)?;
        install()
    }

    fn launch(
        &self,
        root: &Path,
        runtime: &Path,
        version: &str,
        connection: Option<Connection>,
    ) -> Result<Reply, String> {
        let mut slot = self.0.lock().unwrap();
        if let Some(current) = slot.as_mut() {
            if current
                .child
                .try_wait()
                .map_err(|err| err.to_string())?
                .is_some()
            {
                *slot = None;
            } else if connection.is_none() {
                return Ok(current.reply.clone());
            }
        }
        // 新安装没有任何待恢复的配置，直接展示表单；已有设置由受管进程负责检查和解密。
        if connection.is_none() && !root.try_exists().map_err(|err| err.to_string())? {
            return Ok(Reply {
                state: Phase::Setup,
                settings: None,
                has_secret: false,
                scope: String::new(),
                port: 0,
                token: String::new(),
                message: String::new(),
                workspace: String::new(),
            });
        }
        stop(&mut slot, false)?;
        let mut child = Command::new(runtime.join(".venv/Scripts/python.exe"))
            .args(["-B", "-X", "utf8", "-m", "dotclaw.desktop"])
            .current_dir(runtime)
            .env("TIKTOKEN_CACHE_DIR", runtime.join("tokens"))
            .env("OPENBLAS_NUM_THREADS", "1")
            .creation_flags(CREATE_NO_WINDOW)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|err| format!("内置服务无法启动，请检查安装文件。{err}"))?;
        let job = contain(&child).map_err(|err| format!("无法托管服务进程。{err}"))?;
        let launch = json!({
            "root": root, "resources": runtime, "version": version, "connection": connection,
        });
        writeln!(child.stdin.as_mut().unwrap(), "{launch}").map_err(|err| err.to_string())?;
        let stdout = child.stdout.take().unwrap();
        let (tx, rx) = mpsc::sync_channel(1);
        thread::spawn(move || {
            let mut reader = BufReader::new(stdout);
            let mut line = String::new();
            let result = reader.read_line(&mut line).map(|_| line);
            // 启动超时会主动关闭接收端。
            let _ = tx.send(result);
            let _ = io::copy(&mut reader, &mut io::sink());
        });
        let line = rx
            .recv_timeout(Duration::from_secs(90))
            .map_err(|_| "服务启动超时，请检查安装文件及数据目录。")?
            .map_err(|err| err.to_string())?;
        let reply: Reply =
            serde_json::from_str(&line).map_err(|_| "未收到有效的服务回执，请检查安装文件。")?;
        if reply.state == Phase::Ready {
            *slot = Some(Running {
                child,
                _job: job,
                reply: reply.clone(),
            });
        }
        Ok(reply)
    }
}

/// 页面刷新复用已就绪进程；只有提交新配置时才切换连接。
#[tauri::command]
pub async fn connect(app: AppHandle, connection: Option<Connection>) -> Result<Reply, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let resources = app.path().resource_dir().map_err(|err| err.to_string())?;
        let root = if cfg!(debug_assertions) {
            resources.join("debug-host")
        } else {
            app.path()
                .app_local_data_dir()
                .map_err(|err| err.to_string())?
                .join("host")
        };
        let runtime = resources.join("runtime");
        app.state::<Service>().launch(
            &root,
            &runtime,
            &app.package_info().version.to_string(),
            connection,
        )
    })
    .await
    .map_err(|err| err.to_string())?
}

/// 进程状态与网络连通性分别展示，外部断网不会导致本机重启。
#[tauri::command]
pub async fn service_alive(app: AppHandle) -> Result<bool, String> {
    let state = app.state::<Service>();
    let mut slot = state.0.lock().unwrap();
    if let Some(running) = slot.as_mut() {
        if running
            .child
            .try_wait()
            .map_err(|err| err.to_string())?
            .is_none()
        {
            return Ok(true);
        }
        *slot = None;
    }
    Ok(false)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn first_open_shows_setup_without_starting_python() {
        let service = Service::default();
        let empty = env!("CARGO_MANIFEST_DIR");
        let root = Path::new(empty).join("target/nonexistent-first-run");
        let reply = service.launch(&root, &root, "1", None).unwrap();
        assert!(reply.state == Phase::Setup);
        assert!(reply.token.is_empty() && reply.settings.is_none());
        assert!(!root.exists());
        assert!(service
            .install_update(|| panic!("服务未启动时不得进入安装"))
            .is_err());
    }
}
