fn main() {
    #[cfg(feature = "sqlite-extension")]
    {
        println!("cargo:rerun-if-changed=build-support/sqlite.c");
        cc::Build::new()
            .include(stochelo_sqlite_source::INCLUDE)
            .file("build-support/sqlite.c")
            .warnings(false)
            .compile("stochelo_sqlite");
    }
}
