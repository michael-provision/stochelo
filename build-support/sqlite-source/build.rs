fn main() {
    println!(
        "cargo:rustc-env=SQLITE_INCLUDE={}",
        std::env::var("DEP_SQLITE3_INCLUDE").unwrap()
    );
}
