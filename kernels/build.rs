//! Stamps the library with a digest of its sources; `pipeline/native.py` computes the same one
//! and never runs a library built from anything else.
use std::{fs, path::PathBuf};

fn main() {
    let mut sources: Vec<PathBuf> =
        fs::read_dir("src").unwrap().map(|entry| entry.unwrap().path())
            .filter(|path| path.extension().is_some_and(|e| e == "rs")).collect();
    sources.sort();
    let mut digest: u64 = 0xcbf2_9ce4_8422_2325;
    for path in [PathBuf::from("Cargo.toml"), PathBuf::from("build.rs")].iter().chain(&sources) {
        for byte in fs::read(path).unwrap() {
            digest = (digest ^ byte as u64).wrapping_mul(0x100_0000_01b3);
        }
    }
    println!("cargo:rerun-if-changed=src");
    println!("cargo:rerun-if-changed=Cargo.toml");
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rustc-env=ARTEMIS_SOURCE={digest:016x}");
}
