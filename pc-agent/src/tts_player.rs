use std::io::Cursor;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use rodio::{Decoder, OutputStream, Sink, Source};

/// Thread-safe TTS & audio cue player supporting instant `"Stop"` barge-in cancellation.
#[derive(Clone, Default)]
pub struct TtsPlayer {
    active_sink: Arc<Mutex<Option<Arc<Sink>>>>,
    speaking: Arc<AtomicBool>,
    cancelled: Arc<AtomicBool>,
}

impl TtsPlayer {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn is_speaking(&self) -> bool {
        self.speaking.load(Ordering::SeqCst)
    }

    /// Immediately interrupt any active TTS playback.
    pub fn stop(&self) {
        self.cancelled.store(true, Ordering::SeqCst);
        if let Ok(mut guard) = self.active_sink.lock() {
            if let Some(sink) = guard.take() {
                sink.stop();
            }
        }
        self.speaking.store(false, Ordering::SeqCst);
    }

    /// Play MP3 bytes synchronously; returns `true` if completed, `false` if interrupted via `stop()`.
    pub fn play_mp3_blocking(&self, mp3_bytes: Vec<u8>) -> Result<bool, String> {
        self.stop();
        self.cancelled.store(false, Ordering::SeqCst);

        let (_stream, handle) =
            OutputStream::try_default().map_err(|e| format!("Audio output unavailable: {e}"))?;
        let sink = Arc::new(
            Sink::try_new(&handle).map_err(|e| format!("Audio sink creation failed: {e}"))?,
        );
        let source =
            Decoder::new(Cursor::new(mp3_bytes)).map_err(|e| format!("MP3 decode failed: {e}"))?;
        sink.append(source);

        {
            let mut guard = self.active_sink.lock().unwrap_or_else(|e| e.into_inner());
            *guard = Some(sink.clone());
        }
        self.speaking.store(true, Ordering::SeqCst);

        while !sink.empty() {
            if self.cancelled.load(Ordering::SeqCst) {
                sink.stop();
                break;
            }
            thread::sleep(Duration::from_millis(25));
        }

        self.speaking.store(false, Ordering::SeqCst);
        if let Ok(mut guard) = self.active_sink.lock() {
            *guard = None;
        }
        Ok(!self.cancelled.load(Ordering::SeqCst))
    }

    /// Subtle crisp confirmation tick for silent actions (`speech: null`).
    pub fn play_tick(&self) {
        let _ = play_short_tone(880.0, 1175.0, 50, 0.16);
    }

    /// Subtle low-profile cue when Kova starts listening (especially useful in fullscreen audio-only mode).
    pub fn play_wake_cue(&self) {
        let _ = play_short_tone(620.0, 840.0, 45, 0.14);
    }
}

fn play_short_tone(freq_start: f32, freq_end: f32, duration_ms: u32, gain: f32) -> Result<(), String> {
    let (_stream, handle) =
        OutputStream::try_default().map_err(|e| format!("Audio output unavailable: {e}"))?;
    let sink = Sink::try_new(&handle).map_err(|e| format!("Audio sink failed: {e}"))?;
    sink.append(ChimeSource::new(freq_start, freq_end, duration_ms, gain));
    sink.sleep_until_end();
    Ok(())
}

struct ChimeSource {
    sample_rate: u32,
    total_samples: u32,
    idx: u32,
    freq_start: f32,
    freq_end: f32,
    gain: f32,
    phase: f32,
}

impl ChimeSource {
    fn new(freq_start: f32, freq_end: f32, duration_ms: u32, gain: f32) -> Self {
        let sample_rate = 44_100;
        let total_samples = (sample_rate * duration_ms) / 1000;
        Self {
            sample_rate,
            total_samples: total_samples.max(1),
            idx: 0,
            freq_start,
            freq_end,
            gain,
            phase: 0.0,
        }
    }
}

impl Iterator for ChimeSource {
    type Item = f32;

    fn next(&mut self) -> Option<Self::Item> {
        if self.idx >= self.total_samples {
            return None;
        }
        let progress = self.idx as f32 / self.total_samples as f32;
        let freq = self.freq_start + (self.freq_end - self.freq_start) * progress;
        // Smooth Hann-like attack/decay envelope so the tick has zero click artifacts.
        let envelope = (std::f32::consts::PI * progress).sin();
        self.phase += 2.0 * std::f32::consts::PI * freq / self.sample_rate as f32;
        self.idx += 1;
        Some(self.phase.sin() * envelope * self.gain)
    }
}

impl Source for ChimeSource {
    fn current_frame_len(&self) -> Option<usize> {
        None
    }

    fn channels(&self) -> u16 {
        1
    }

    fn sample_rate(&self) -> u32 {
        self.sample_rate
    }

    fn total_duration(&self) -> Option<Duration> {
        Some(Duration::from_millis(
            (self.total_samples as u64 * 1000) / self.sample_rate as u64,
        ))
    }
}
