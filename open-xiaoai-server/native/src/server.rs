use crate::python::PythonManager;
use open_xiaoai::base::{AppError, VERSION};
use open_xiaoai::services::audio::config::AudioConfig;
use open_xiaoai::services::connect::data::{Event, Request, Response, Stream};
use open_xiaoai::services::connect::handler::MessageHandler;
use open_xiaoai::services::connect::message::{MessageManager, WsStream};
use open_xiaoai::services::connect::rpc::RPC;
use open_xiaoai::services::speaker::SpeakerManager;
use open_xiaoai::utils::task::TaskManager;
use pyo3::types::PyBytes;
use pyo3::types::PyString;
use pyo3::Python;
use serde_json::json;
use std::env;
use std::time::Duration;
use tokio::net::{TcpListener, TcpStream};
use tokio_tungstenite::tungstenite::{Bytes, Message};
use tokio_tungstenite::{accept_async, accept_hdr_async};

pub struct AppServer;

/// WebSocket Ping 间隔。对端（tungstenite）会自动回 Pong。
const PING_INTERVAL: Duration = Duration::from_secs(15);

/// 读空闲超时：超过这段时间没有收到任何帧（含 Ping 触发的 Pong）就认为
/// 连接已死，断开后回到 accept 循环等待音箱重连。
const IDLE_TIMEOUT: Duration = Duration::from_secs(45);

/// Check if audio input is enabled via environment variable.
/// Supports: "true"/"false", "1"/"0", "yes"/"no", etc.
/// Defaults to true if not set or invalid.
fn is_audio_input_enabled() -> bool {
    match env::var("AUDIO_INPUT_ENABLE") {
        Ok(val) => {
            let val = val.trim().to_lowercase();
            matches!(val.as_str(), "true" | "1" | "yes" | "on")
        }
        Err(_) => true,
    }
}

async fn test() -> Result<(), AppError> {
    SpeakerManager::play_text("已连接").await?;

    // Only start recording if audio input is enabled
    if is_audio_input_enabled() {
        let _ = RPC::instance()
            .call_remote(
                "start_recording",
                Some(json!(AudioConfig {
                    pcm: "noop".into(),
                    channels: 1,
                    bits_per_sample: 16,
                    sample_rate: 16000,
                    period_size: 1440 / 4,
                    buffer_size: 1440,
                })),
                None,
            )
            .await;
    }

    // aplay is started lazily by ensure_player_ready() on first audio send,
    // avoiding empty-buffer underruns from idling aplay processes.

    Ok(())
}

impl AppServer {
    pub async fn connect(stream: TcpStream) -> Result<WsStream, AppError> {
        let expected_token = std::env::var("OPEN_XIAOAI_TOKEN").unwrap_or_default();
        if !expected_token.is_empty() {
            use tokio_tungstenite::tungstenite::handshake::server::{ErrorResponse, Request, Response};
            let ws_stream = accept_hdr_async(stream, move |req: &Request, response: Response| {
                let auth = req
                    .headers()
                    .get("Authorization")
                    .and_then(|v| v.to_str().ok())
                    .unwrap_or("");
                if auth != format!("Bearer {}", expected_token) {
                    let error: ErrorResponse = tokio_tungstenite::tungstenite::http::Response::builder()
                        .status(401)
                        .body(Some("Unauthorized".to_string()))
                        .unwrap();
                    return Err(error);
                }
                Ok(response)
            })
            .await?;
            Ok(WsStream::Server(ws_stream))
        } else {
            let ws_stream = accept_async(stream).await?;
            Ok(WsStream::Server(ws_stream))
        }
    }

    pub async fn run() {
        let addr = "0.0.0.0:4399";
        let listener = TcpListener::bind(&addr)
            .await
            .expect(format!("[AppServer] ❌ 绑定地址失败: {}", &addr).as_str());
        crate::pylog!("[AppServer] ✅ 已启动: {:?}", addr);
        while let Ok((stream, addr)) = listener.accept().await {
            // 同一时刻只处理一个连接
            AppServer::handle_connection(stream, addr).await;
        }
    }

    async fn handle_connection(stream: TcpStream, addr: std::net::SocketAddr) {
        let ws_stream = match AppServer::connect(stream).await {
            Ok(ws_stream) => ws_stream,
            Err(e) => {
                let msg = e.to_string();
                if msg.contains("401") || msg.contains("Unauthorized") {
                    crate::pylog!("[AppServer] ❌ 鉴权失败: {}", addr);
                } else {
                    crate::pylog!("[AppServer] ❌ 连接异常: {} ({})", addr, msg);
                }
                return;
            }
        };
        crate::pylog!("[AppServer] ✅ 已连接: {:?}", addr);
        AppServer::init(ws_stream).await;
        // 带空闲超时读取：音箱悄悄掉线（无 FIN/RST）时，旧连接不会永远挂住
        // accept 循环，否则音箱重连也会被挡在门外，只能重启服务端。
        if let Err(e) = MessageManager::instance()
            .process_messages_with_idle_timeout(Some(IDLE_TIMEOUT))
            .await
        {
            crate::pylog!("[AppServer] ❌ 消息处理异常: {}", e);
        }
        AppServer::dispose().await;
        crate::pylog!("[AppServer] ❌ 已断开连接");
    }

    async fn init(ws_stream: WsStream) {
        MessageManager::instance().init(ws_stream).await;
        MessageHandler::<Event>::instance()
            .set_handler(on_event)
            .await;
        MessageHandler::<Stream>::instance()
            .set_handler(on_stream)
            .await;

        let rpc = RPC::instance();
        rpc.add_command("get_version", get_version).await;

        let test = tokio::spawn(async move {
            tokio::time::sleep(std::time::Duration::from_secs(1)).await;
            let _ = test().await;
        });
        TaskManager::instance().add("test", test).await;

        // 心跳：定期发 Ping，对端自动回 Pong，这些 Pong 会刷新
        // process_messages 的空闲超时。没有心跳的话，正常的空闲连接和已经
        // 死掉的连接在读取端完全一样，无法区分。
        let keepalive = tokio::spawn(async move {
            let mut ticker = tokio::time::interval(PING_INTERVAL);
            // interval 的第一次 tick 会立即返回，先消费掉
            ticker.tick().await;
            loop {
                ticker.tick().await;
                if MessageManager::instance()
                    .send(Message::Ping(Bytes::new()))
                    .await
                    .is_err()
                {
                    break;
                }
            }
        });
        TaskManager::instance().add("keepalive", keepalive).await;
    }

    async fn dispose() {
        MessageManager::instance().dispose().await;
        TaskManager::instance().dispose("keepalive").await;
        TaskManager::instance().dispose("test").await;
    }
}

async fn get_version(_: Request) -> Result<Response, AppError> {
    let data = json!(VERSION.to_string());
    Ok(Response::from_data(data))
}

async fn on_stream(stream: Stream) -> Result<(), AppError> {
    let Stream { tag, bytes, .. } = stream;
    match tag.as_str() {
        "record" => {
            let data = Python::with_gil(|py| PyBytes::new(py, &bytes).into());
            // 音频回调里的 Python 异常只应丢掉这一帧。这里显式记录，避免
            // 出错时完全没有日志（上层调用点是 `let _ =`，错误会被丢弃）。
            if let Err(e) = PythonManager::instance().call_fn("on_input_data", Some(data)) {
                crate::pylog_error!("[AppServer] on_input_data 回调异常: {}", e);
            }
        }
        _ => {}
    }
    Ok(())
}

async fn on_event(event: Event) -> Result<(), AppError> {
    let event_json = serde_json::to_string(&event)?;
    let data = Python::with_gil(|py| PyString::new(py, &event_json).into());
    if let Err(e) = PythonManager::instance().call_fn("on_event", Some(data)) {
        crate::pylog_error!("[AppServer] on_event 回调异常: {}", e);
    }
    Ok(())
}
