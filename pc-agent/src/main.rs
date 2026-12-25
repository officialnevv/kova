#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use pc_agent::audio_control::AudioDucker;
use pc_agent::brain_client::BrainClient;
use pc_agent::config::Config;
use pc_agent::control_server::spawn_control_server;
use pc_agent::presence::spawn_presence_loop;
use pc_agent::tts_player::TtsPlayer;
use pc_agent::ui::{run_ui_loop, UiSender};
use pc_agent::voice::{spawn_voice_pipeline, VoiceController};

fn main() {
    let config = Config::from_env();
    eprintln!(
        "[kova] Starting Kova PC Agent (brain={}, models={})",
        config.brain_url,
        config.models_dir.display()
    );

    let brain = BrainClient::new(config.brain_url.clone());
    let tts = TtsPlayer::new();
    let ducker = AudioDucker::new();
    let ui_sender = UiSender::new();

    let voice_controller = VoiceController::new(&config, brain.clone(), tts, ducker, ui_sender.clone());

    spawn_control_server(config.clone());
    spawn_presence_loop(config.clone(), brain, ui_sender.clone());
    spawn_voice_pipeline(config, voice_controller.clone());

    if let Err(err) = run_ui_loop(ui_sender, voice_controller) {
        eprintln!("[kova] Fatal UI error: {err}");
        std::process::exit(1);
    }
}
