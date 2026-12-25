use std::collections::VecDeque;
use std::fs::{self, File};
use std::io::Write;
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc};
use std::thread;
use std::time::{Duration, Instant};

use cpal::traits::{DeviceTrait, HostTrait, StreamTrait};
use cpal::{SampleFormat, StreamConfig};
use tract_onnx::prelude::*;

use crate::audio_control::AudioDucker;
use crate::brain_client::BrainClient;
use crate::config::Config;
use crate::tts_player::TtsPlayer;
use crate::ui::{PillState, UiCommand, UiSender};
use crate::win_system::is_fullscreen_exclusive;

const TARGET_SAMPLE_RATE: u32 = 16_000;
const VAD_FRAME_SAMPLES: usize = 512; // 32ms @ 16kHz (Silero VAD v5 standard)
const OWW_STEP_SAMPLES: usize = 1280; // 80ms @ 16kHz (openWakeWord standard)
const ENERGY_VAD_THRESHOLD: f32 = 0.018;
const BARGE_IN_RMS_THRESHOLD: f32 = 0.055;
const BARGE_IN_CONSECUTIVE_FRAMES: usize = 7; // ~224ms loud speech interrupts TTS
const MAX_UTTERANCE_SECS: u64 = 12;
const END_OF_SPEECH_SILENCE_MS: u64 = 900;
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// Handle exposed to UI/hotkeys to submit typed prompts or cancel speech cleanly.
#[derive(Clone)]
pub struct VoiceController {
    brain: BrainClient,
    tts: TtsPlayer,
    ducker: AudioDucker,
    ui: UiSender,
    duck_factor: f32,
    manual_wake: Arc<AtomicBool>,
}

impl VoiceController {
    pub fn new(
        config: &Config,
        brain: BrainClient,
        tts: TtsPlayer,
        ducker: AudioDucker,
        ui: UiSender,
    ) -> Self {
        Self {
            brain,
            tts,
            ducker,
            ui,
            duck_factor: config.duck_factor,
            manual_wake: Arc::new(AtomicBool::new(false)),
        }
    }

    pub fn stop_speech(&self) {
        self.tts.stop();
        self.ui.send(UiCommand::HidePill);
    }

    /// Submit text from `Alt+Space` quick bar asynchronously (pill + TTS/tick + audio ducking).
    pub fn submit_text_async(&self, text: String) {
        let trimmed = text.trim().to_string();
        if trimmed.is_empty() {
            return;
        }
        let this = self.clone();
        thread::Builder::new()
            .name("kova-quick-ask".into())
            .spawn(move || {
                if is_stop_command(&trimmed) {
                    this.stop_speech();
                    return;
                }
                if this.run_ask_and_speak(&trimmed) {
                    this.ui.send(UiCommand::HidePill);
                }
            })
            .ok();
    }

    fn run_ask_and_speak(&self, prompt: &str) -> bool {
        let fullscreen = is_fullscreen_exclusive();
        if !fullscreen {
            self.ui.send(UiCommand::ShowPill {
                state: PillState::Thinking,
                subtitle: "Thinking...".to_string(),
            });
        }

        let reply = match self.brain.ask(prompt) {
            Ok(r) => r,
            Err(err) => {
                eprintln!("[kova] Brain /ask error: {err}");
                if !fullscreen {
                    self.ui.send(UiCommand::ShowPill {
                        state: PillState::Done,
                        subtitle: "Couldn't reach Kova Brain".to_string(),
                    });
                    thread::sleep(Duration::from_secs(2));
                    self.ui.send(UiCommand::HidePill);
                }
                return false;
            }
        };

        let subtitle = if reply.subtitle.trim().is_empty() {
            reply
                .speech
                .clone()
                .unwrap_or_else(|| "Done".to_string())
        } else {
            reply.subtitle.clone()
        };

        if let Some(speech) = reply.speech.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
            let _duck = self.ducker.acquire(self.duck_factor);
            if !fullscreen {
                self.ui.send(UiCommand::ShowPill {
                    state: PillState::Speaking,
                    subtitle,
                });
            }
            match self.brain.tts(speech) {
                Ok(mp3) => {
                    let completed = self.tts.play_mp3_blocking(mp3).unwrap_or(false);
                    if !completed {
                        self.ui.send(UiCommand::HidePill);
                        return false;
                    }
                    true
                }
                Err(err) => {
                    eprintln!("[kova] Brain /tts error: {err}");
                    self.tts.play_tick();
                    thread::sleep(Duration::from_millis(1600));
                    true
                }
            }
        } else {
            // Silent action: brief subtitle (if desktop) + subtle confirmation tick.
            if !fullscreen {
                self.ui.send(UiCommand::ShowPill {
                    state: PillState::Done,
                    subtitle,
                });
            }
            self.tts.play_tick();
            if !fullscreen {
                thread::sleep(Duration::from_millis(1800));
                self.ui.send(UiCommand::HidePill);
            }
            false
        }
    }
}

pub fn spawn_voice_pipeline(config: Config, controller: VoiceController) {
    thread::Builder::new()
        .name("kova-voice".into())
        .spawn(move || {
            run_voice_loop(config, controller);
        })
        .expect("failed to spawn voice thread");
}

fn run_voice_loop(config: Config, controller: VoiceController) {
    let mut vad = VadEngine::load(&config.models_dir);
    let mut wake = WakeWordEngine::load(&config.models_dir);

    let (tx, rx) = mpsc::sync_channel::<Vec<f32>>(64);
    let _stream = match start_mic_capture(tx) {
        Ok(s) => s,
        Err(err) => {
            eprintln!(
                "[kova] Microphone unavailable ({err}); voice wake disabled (Alt+Space & tray remain active)."
            );
            return;
        }
    };

    let mut sample_buf: Vec<f32> = Vec::with_capacity(4096);
    let mut oww_buf: Vec<f32> = Vec::with_capacity(2048);
    let mut barge_frames: usize = 0;

    enum State {
        Idle,
        Listening {
            started: Instant,
            last_voice: Instant,
            heard_voice: bool,
            audio: Vec<f32>,
            _duck: crate::audio_control::DuckGuard,
        },
        FollowUp {
            deadline: Instant,
        },
    }

    let mut state = State::Idle;
    let followup_dur = Duration::from_secs(config.followup_window_secs);

    while let Ok(chunk) = rx.recv() {
        // While TTS is speaking, watch for loud barge-in ("Stop!") to interrupt playback immediately.
        if controller.tts.is_speaking() {
            let level = rms(&chunk);
            if level > BARGE_IN_RMS_THRESHOLD {
                barge_frames += 1;
                if barge_frames >= BARGE_IN_CONSECUTIVE_FRAMES {
                    barge_frames = 0;
                    controller.stop_speech();
                    state = State::Idle;
                }
            } else {
                barge_frames = 0;
            }
            continue;
        }
        barge_frames = 0;

        sample_buf.extend_from_slice(&chunk);
        oww_buf.extend_from_slice(&chunk);

        while sample_buf.len() >= VAD_FRAME_SAMPLES {
            let frame: Vec<f32> = sample_buf.drain(..VAD_FRAME_SAMPLES).collect();
            let frame_rms = rms(&frame);
            let is_speech = vad.is_speech(&frame, frame_rms);

            match &mut state {
                State::Idle => {
                    let mut triggered = controller.manual_wake.swap(false, Ordering::SeqCst);
                    while oww_buf.len() >= OWW_STEP_SAMPLES {
                        let oww_chunk: Vec<f32> = oww_buf.drain(..OWW_STEP_SAMPLES).collect();
                        if wake.process_chunk(&oww_chunk) {
                            triggered = true;
                        }
                    }
                    if triggered {
                        let duck = controller.ducker.acquire(config.duck_factor);
                        let fullscreen = is_fullscreen_exclusive();
                        controller.tts.play_wake_cue();
                        if !fullscreen {
                            controller.ui.send(UiCommand::ShowPill {
                                state: PillState::Listening,
                                subtitle: "Listening...".to_string(),
                            });
                        }
                        let now = Instant::now();
                        state = State::Listening {
                            started: now,
                            last_voice: now,
                            heard_voice: false,
                            audio: Vec::with_capacity(TARGET_SAMPLE_RATE as usize * 4),
                            _duck: duck,
                        };
                    }
                }
                State::Listening {
                    started,
                    last_voice,
                    heard_voice,
                    audio,
                    ..
                } => {
                    oww_buf.clear();
                    audio.extend_from_slice(&frame);
                    controller
                        .ui
                        .send(UiCommand::UpdateLevel((frame_rms * 8.0).clamp(0.05, 1.0)));

                    if is_speech {
                        *heard_voice = true;
                        *last_voice = Instant::now();
                    }

                    let elapsed = started.elapsed();
                    let silence = last_voice.elapsed();
                    let done = (*heard_voice && silence >= Duration::from_millis(END_OF_SPEECH_SILENCE_MS))
                        || (!*heard_voice && elapsed >= Duration::from_secs(4))
                        || elapsed >= Duration::from_secs(MAX_UTTERANCE_SECS);

                    if done {
                        let captured = std::mem::take(audio);
                        let had_voice = *heard_voice;
                        // Dropping previous state releases DuckGuard cleanly before Brain/TTS.
                        state = State::Idle;

                        if !had_voice || captured.len() < TARGET_SAMPLE_RATE as usize / 4 {
                            controller.ui.send(UiCommand::HidePill);
                            continue;
                        }

                        let transcript = transcribe_windows_sapi(&captured).unwrap_or_default();
                        let cleaned = transcript.trim();
                        if cleaned.is_empty() || is_stop_command(cleaned) {
                            controller.stop_speech();
                            continue;
                        }

                        let spoke = controller.run_ask_and_speak(cleaned);
                        if spoke {
                            // Open 6-second follow-up window without repeating "Hey Kova".
                            if !is_fullscreen_exclusive() {
                                controller.ui.send(UiCommand::ShowPill {
                                    state: PillState::Listening,
                                    subtitle: "Listening...".to_string(),
                                });
                            }
                            state = State::FollowUp {
                                deadline: Instant::now() + followup_dur,
                            };
                        } else {
                            controller.ui.send(UiCommand::HidePill);
                        }
                    }
                }
                State::FollowUp { deadline } => {
                    oww_buf.clear();
                    if Instant::now() >= *deadline {
                        controller.ui.send(UiCommand::HidePill);
                        state = State::Idle;
                        continue;
                    }
                    if is_speech {
                        let duck = controller.ducker.acquire(config.duck_factor);
                        let now = Instant::now();
                        let mut audio = Vec::with_capacity(TARGET_SAMPLE_RATE as usize * 4);
                        audio.extend_from_slice(&frame);
                        state = State::Listening {
                            started: now,
                            last_voice: now,
                            heard_voice: true,
                            audio,
                            _duck: duck,
                        };
                    }
                }
            }
        }
    }
}

/// Detect `"Stop"` / cancel commands for immediate cut-off.
pub fn is_stop_command(text: &str) -> bool {
    let normalized: String = text
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || c.is_ascii_whitespace())
        .collect::<String>()
        .to_ascii_lowercase();
    let trimmed = normalized.split_whitespace().collect::<Vec<_>>().join(" ");
    matches!(
        trimmed.as_str(),
        "stop"
            | "kova stop"
            | "hey kova stop"
            | "cancel"
            | "nevermind"
            | "never mind"
            | "be quiet"
            | "shut up"
    )
}

pub fn rms(samples: &[f32]) -> f32 {
    if samples.is_empty() {
        return 0.0;
    }
    let sum_sq: f32 = samples.iter().map(|s| s * s).sum();
    (sum_sq / samples.len() as f32).sqrt()
}

/// Downmix multi-channel audio and linearly resample to 16kHz mono `f32`.
pub fn resample_to_16k_mono(input: &[f32], channels: usize, in_rate: u32) -> Vec<f32> {
    if input.is_empty() || channels == 0 || in_rate == 0 {
        return Vec::new();
    }
    let frames = input.len() / channels;
    if frames == 0 {
        return Vec::new();
    }
    let mut mono = Vec::with_capacity(frames);
    for f in 0..frames {
        let mut acc = 0.0f32;
        for ch in 0..channels {
            acc += input[f * channels + ch];
        }
        mono.push(acc / channels as f32);
    }

    if in_rate == TARGET_SAMPLE_RATE {
        return mono;
    }

    let ratio = in_rate as f64 / TARGET_SAMPLE_RATE as f64;
    let out_len = ((mono.len() as f64) / ratio).floor() as usize;
    let mut out = Vec::with_capacity(out_len);
    for i in 0..out_len {
        let src_pos = i as f64 * ratio;
        let idx = src_pos.floor() as usize;
        let frac = (src_pos - idx as f64) as f32;
        let a = mono[idx.min(mono.len() - 1)];
        let b = mono[(idx + 1).min(mono.len() - 1)];
        out.push(a + (b - a) * frac);
    }
    out
}

fn start_mic_capture(tx: mpsc::SyncSender<Vec<f32>>) -> Result<cpal::Stream, String> {
    let host = cpal::default_host();
    let device = host
        .default_input_device()
        .ok_or_else(|| "No default input audio device".to_string())?;
    let supported = device
        .default_input_config()
        .map_err(|e| format!("default_input_config failed: {e}"))?;
    let channels = supported.channels() as usize;
    let sample_rate = supported.sample_rate().0;
    let config: StreamConfig = supported.clone().into();
    let err_fn = |err| eprintln!("[kova] Mic stream error: {err}");

    let stream = match supported.sample_format() {
        SampleFormat::F32 => device.build_input_stream(
            &config,
            move |data: &[f32], _| {
                let resampled = resample_to_16k_mono(data, channels, sample_rate);
                if !resampled.is_empty() {
                    let _ = tx.try_send(resampled);
                }
            },
            err_fn,
            None,
        ),
        SampleFormat::I16 => device.build_input_stream(
            &config,
            move |data: &[i16], _| {
                let floats: Vec<f32> = data.iter().map(|&s| s as f32 / i16::MAX as f32).collect();
                let resampled = resample_to_16k_mono(&floats, channels, sample_rate);
                if !resampled.is_empty() {
                    let _ = tx.try_send(resampled);
                }
            },
            err_fn,
            None,
        ),
        SampleFormat::U16 => device.build_input_stream(
            &config,
            move |data: &[u16], _| {
                let floats: Vec<f32> = data
                    .iter()
                    .map(|&s| (s as f32 - 32768.0) / 32768.0)
                    .collect();
                let resampled = resample_to_16k_mono(&floats, channels, sample_rate);
                if !resampled.is_empty() {
                    let _ = tx.try_send(resampled);
                }
            },
            err_fn,
            None,
        ),
        other => return Err(format!("Unsupported mic sample format: {other:?}")),
    }
    .map_err(|e| format!("build_input_stream failed: {e}"))?;

    stream
        .play()
        .map_err(|e| format!("mic stream play failed: {e}"))?;
    Ok(stream)
}

type RunnableOnnx = SimplePlan<TypedFact, Box<dyn TypedOp>, Graph<TypedFact, Box<dyn TypedOp>>>;

/// Silero VAD ONNX wrapper with seamless adaptive-energy fallback when model file is absent.
struct VadEngine {
    model: Option<RunnableOnnx>,
    state: Vec<f32>, // [2, 1, 128] state tensor for Silero VAD v5
}

impl VadEngine {
    fn load(models_dir: &Path) -> Self {
        let path = models_dir.join("silero_vad.onnx");
        if !path.is_file() {
            eprintln!(
                "[kova] Silero VAD model not found at {}; using energy-based VAD fallback.",
                path.display()
            );
            return Self {
                model: None,
                state: Vec::new(),
            };
        }
        match tract_onnx::onnx()
            .model_for_path(&path)
            .and_then(|m| m.into_optimized())
            .and_then(|m| m.into_runnable())
        {
            Ok(plan) => {
                eprintln!("[kova] Loaded Silero VAD ONNX from {}", path.display());
                Self {
                    model: Some(plan),
                    state: vec![0.0; 2 * 128],
                }
            }
            Err(err) => {
                eprintln!(
                    "[kova] Could not load Silero VAD ONNX ({err}); using energy-based VAD fallback."
                );
                Self {
                    model: None,
                    state: Vec::new(),
                }
            }
        }
    }

    fn is_speech(&mut self, frame_512: &[f32], frame_rms: f32) -> bool {
        if let Some(plan) = &self.model {
            if frame_512.len() == VAD_FRAME_SAMPLES {
                let input = tract_ndarray::Array2::from_shape_vec(
                    (1, VAD_FRAME_SAMPLES),
                    frame_512.to_vec(),
                );
                let state_arr =
                    tract_ndarray::Array3::from_shape_vec((2, 1, 128), self.state.clone());
                let sr = tract_ndarray::arr0(TARGET_SAMPLE_RATE as i64);
                if let (Ok(inp), Ok(st)) = (input, state_arr) {
                    if let Ok(outputs) = plan.run(tvec!(
                        inp.into_tensor().into(),
                        st.into_tensor().into(),
                        sr.into_tensor().into()
                    )) {
                        if let Some(next_st) = outputs.get(1) {
                            if let Ok(slice) = next_st.as_slice::<f32>() {
                                if slice.len() == self.state.len() {
                                    self.state.copy_from_slice(slice);
                                }
                            }
                        }
                        if let Some(prob_t) = outputs.first() {
                            if let Ok(slice) = prob_t.as_slice::<f32>() {
                                if let Some(&prob) = slice.first() {
                                    return prob > 0.5;
                                }
                            }
                        }
                    }
                }
            }
        }
        frame_rms > ENERGY_VAD_THRESHOLD
    }
}

/// 3-stage openWakeWord ONNX pipeline (`melspectrogram.onnx` -> `embedding_model.onnx` -> `hey_kova.onnx`).
struct WakeWordEngine {
    pipeline: Option<OwwPipeline>,
}

struct OwwPipeline {
    mel: RunnableOnnx,
    embedding: RunnableOnnx,
    wake: RunnableOnnx,
    mel_frames: VecDeque<[f32; 32]>,
    embeddings: VecDeque<[f32; 96]>,
    last_trigger: Instant,
}

impl WakeWordEngine {
    fn load(models_dir: &Path) -> Self {
        let mel_path = models_dir.join("melspectrogram.onnx");
        let emb_path = models_dir.join("embedding_model.onnx");
        let wake_path = models_dir.join("hey_kova.onnx");

        if !mel_path.is_file() || !emb_path.is_file() || !wake_path.is_file() {
            eprintln!(
                "[kova] openWakeWord ONNX models not found in {} (expected melspectrogram.onnx, embedding_model.onnx, hey_kova.onnx); wake-word idle listening inactive, Alt+Space & tray active.",
                models_dir.display()
            );
            return Self { pipeline: None };
        }

        let load_plan = |p: &PathBuf| {
            tract_onnx::onnx()
                .model_for_path(p)
                .and_then(|m| m.into_optimized())
                .and_then(|m| m.into_runnable())
        };

        match (load_plan(&mel_path), load_plan(&emb_path), load_plan(&wake_path)) {
            (Ok(mel), Ok(embedding), Ok(wake)) => {
                eprintln!("[kova] Loaded openWakeWord ONNX pipeline from {}", models_dir.display());
                Self {
                    pipeline: Some(OwwPipeline {
                        mel,
                        embedding,
                        wake,
                        mel_frames: VecDeque::with_capacity(96),
                        embeddings: VecDeque::with_capacity(24),
                        last_trigger: Instant::now() - Duration::from_secs(10),
                    }),
                }
            }
            (m, e, w) => {
                eprintln!(
                    "[kova] Could not initialize openWakeWord ONNX models (mel={}, emb={}, wake={}); continuing without wake word.",
                    m.is_ok(),
                    e.is_ok(),
                    w.is_ok()
                );
                Self { pipeline: None }
            }
        }
    }

    fn process_chunk(&mut self, samples_1280: &[f32]) -> bool {
        let Some(p) = &mut self.pipeline else {
            return false;
        };
        if p.last_trigger.elapsed() < Duration::from_secs(2) {
            return false;
        }
        // openWakeWord melspectrogram expects 16-bit PCM scaled float input `[1, N]`.
        let scaled: Vec<f32> = samples_1280.iter().map(|s| s * 32768.0).collect();
        let Ok(mel_in) = tract_ndarray::Array2::from_shape_vec((1, scaled.len()), scaled) else {
            return false;
        };
        let Ok(mel_out) = p.mel.run(tvec!(mel_in.into_tensor().into())) else {
            return false;
        };
        let Some(mel_tensor) = mel_out.first() else {
            return false;
        };
        let Ok(mel_slice) = mel_tensor.as_slice::<f32>() else {
            return false;
        };

        for chunk in mel_slice.chunks_exact(32) {
            let mut row = [0.0f32; 32];
            for (i, &v) in chunk.iter().enumerate() {
                row[i] = v / 10.0 + 2.0;
            }
            p.mel_frames.push_back(row);
            while p.mel_frames.len() > 76 {
                p.mel_frames.pop_front();
            }
        }
        if p.mel_frames.len() < 76 {
            return false;
        }

        let mut flat_mel = Vec::with_capacity(76 * 32);
        for row in &p.mel_frames {
            flat_mel.extend_from_slice(row);
        }
        let Ok(emb_in) = tract_ndarray::Array4::from_shape_vec((1, 76, 32, 1), flat_mel) else {
            return false;
        };
        let Ok(emb_out) = p.embedding.run(tvec!(emb_in.into_tensor().into())) else {
            return false;
        };
        let Some(emb_tensor) = emb_out.first() else {
            return false;
        };
        let Ok(emb_slice) = emb_tensor.as_slice::<f32>() else {
            return false;
        };
        if emb_slice.len() < 96 {
            return false;
        }
        let mut emb = [0.0f32; 96];
        emb.copy_from_slice(&emb_slice[..96]);
        p.embeddings.push_back(emb);
        while p.embeddings.len() > 16 {
            p.embeddings.pop_front();
        }
        if p.embeddings.len() < 16 {
            return false;
        }

        let mut flat_emb = Vec::with_capacity(16 * 96);
        for row in &p.embeddings {
            flat_emb.extend_from_slice(row);
        }
        let Ok(wake_in) = tract_ndarray::Array3::from_shape_vec((1, 16, 96), flat_emb) else {
            return false;
        };
        let Ok(wake_out) = p.wake.run(tvec!(wake_in.into_tensor().into())) else {
            return false;
        };
        let score = wake_out
            .first()
            .and_then(|t| t.as_slice::<f32>().ok())
            .and_then(|s| s.first().copied())
            .unwrap_or(0.0);

        if score >= 0.5 {
            p.last_trigger = Instant::now();
            p.mel_frames.clear();
            p.embeddings.clear();
            return true;
        }
        false
    }
}

/// Transcribe 16kHz mono float audio locally via Windows built-in `System.Speech` (zero cloud keys, hidden window).
fn transcribe_windows_sapi(samples: &[f32]) -> Result<String, String> {
    let wav_path = std::env::temp_dir().join(format!("kova_stt_{}.wav", std::process::id()));
    write_wav_16k_mono(&wav_path, samples)?;

    let script = r#"
Add-Type -AssemblyName System.Speech
$rec = New-Object System.Speech.Recognition.SpeechRecognitionEngine
$rec.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
$rec.SetInputToWaveFile($env:KOVA_WAV_PATH)
$parts = @()
while ($true) {
    $res = $rec.Recognize()
    if ($null -eq $res) { break }
    if ($res.Text) { $parts += $res.Text }
}
$rec.Dispose()
[Console]::Out.Write(($parts -join ' ').Trim())
"#;

    let output = Command::new("powershell.exe")
        .args([
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-Command",
            script,
        ])
        .env("KOVA_WAV_PATH", &wav_path)
        .creation_flags(CREATE_NO_WINDOW)
        .output()
        .map_err(|e| format!("Failed launching Windows SAPI recognizer: {e}"))?;

    let _ = fs::remove_file(&wav_path);

    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        return Err(format!("SAPI STT failed: {}", stderr.trim()));
    }
    Ok(String::from_utf8_lossy(&output.stdout).trim().to_string())
}

fn write_wav_16k_mono(path: &Path, samples: &[f32]) -> Result<(), String> {
    let mut f = File::create(path).map_err(|e| format!("Create WAV failed: {e}"))?;
    let data_bytes = (samples.len() * 2) as u32;
    let riff_size = 36 + data_bytes;
    let byte_rate = TARGET_SAMPLE_RATE * 2;

    f.write_all(b"RIFF").map_err(|e| e.to_string())?;
    f.write_all(&riff_size.to_le_bytes()).map_err(|e| e.to_string())?;
    f.write_all(b"WAVEfmt ").map_err(|e| e.to_string())?;
    f.write_all(&16u32.to_le_bytes()).map_err(|e| e.to_string())?;
    f.write_all(&1u16.to_le_bytes()).map_err(|e| e.to_string())?; // PCM
    f.write_all(&1u16.to_le_bytes()).map_err(|e| e.to_string())?; // mono
    f.write_all(&TARGET_SAMPLE_RATE.to_le_bytes()).map_err(|e| e.to_string())?;
    f.write_all(&byte_rate.to_le_bytes()).map_err(|e| e.to_string())?;
    f.write_all(&2u16.to_le_bytes()).map_err(|e| e.to_string())?; // block align
    f.write_all(&16u16.to_le_bytes()).map_err(|e| e.to_string())?; // bits per sample
    f.write_all(b"data").map_err(|e| e.to_string())?;
    f.write_all(&data_bytes.to_le_bytes()).map_err(|e| e.to_string())?;

    let mut pcm = Vec::with_capacity(samples.len() * 2);
    for &s in samples {
        let v = (s.clamp(-1.0, 1.0) * i16::MAX as f32) as i16;
        pcm.extend_from_slice(&v.to_le_bytes());
    }
    f.write_all(&pcm).map_err(|e| e.to_string())?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stop_command_detection() {
        assert!(is_stop_command("Stop!"));
        assert!(is_stop_command("  hey kova, stop. "));
        assert!(is_stop_command("Cancel"));
        assert!(is_stop_command("Never mind"));
        assert!(!is_stop_command("play starboy on spotify"));
        assert!(!is_stop_command("don't stop believing"));
    }

    #[test]
    fn resample_stereo_48k_to_mono_16k() {
        // 480 stereo frames (960 samples) @ 48kHz => 160 mono frames @ 16kHz
        let input: Vec<f32> = (0..960).map(|i| if i % 2 == 0 { 0.4 } else { 0.8 }).collect();
        let out = resample_to_16k_mono(&input, 2, 48_000);
        assert_eq!(out.len(), 160);
        assert!((out[0] - 0.6).abs() < 1e-4);
    }
}
