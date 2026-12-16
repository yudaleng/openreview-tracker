fn main() {
    println!("cargo:rerun-if-env-changed=TAURI_UPDATER_PUBKEY");
    println!("cargo:rerun-if-env-changed=OPENREVIEW_TRACKER_GITHUB_REPO");
    println!("cargo:rerun-if-env-changed=GITHUB_REPOSITORY");

    let attributes = tauri_build::Attributes::new().app_manifest(
        tauri_build::AppManifest::new().commands(&[
            "open_main_window",
            "hide_tray_popover",
            "quit_app",
            "get_desktop_info",
            "set_autostart",
            "check_for_updates",
            "install_update",
            "open_external_url",
            "set_app_language",
            "send_desktop_notification",
        ]),
    );
    tauri_build::try_build(attributes).expect("failed to run tauri-build");
}
