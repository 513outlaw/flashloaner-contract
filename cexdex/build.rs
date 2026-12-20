fn main() {
    println!("cargo:rerun-if-changed=cpp/trigger.cpp");
    cc::Build::new().cpp(true).file("cpp/trigger.cpp").flag_if_supported("-std=c++17").opt_level(3).compile("trigger");
}
