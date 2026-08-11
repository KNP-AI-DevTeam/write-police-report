use std::env;
use std::path::Path;

const VERSION: &str = env!("CARGO_PKG_VERSION");

fn main() {
    if let Err(err) = run() {
        eprintln!("unhwp error: {err}");
        std::process::exit(1);
    }
}

fn run() -> Result<(), Box<dyn std::error::Error>> {
    let args = env::args().skip(1).collect::<Vec<_>>();
    match args.as_slice() {
        [command, path] if command == "text" => print_text(path),
        [flag] if flag == "--version" || flag == "-V" => {
            println!("unhwp {VERSION}");
            Ok(())
        }
        [flag] if flag == "--help" || flag == "-h" => {
            print_help();
            Ok(())
        }
        _ => {
            print_help();
            Err("usage: unhwp text <path>".into())
        }
    }
}

fn print_text(path: impl AsRef<Path>) -> Result<(), Box<dyn std::error::Error>> {
    let text = unhwp::extract_text(path)?;
    println!("{}", text.trim());
    Ok(())
}

fn print_help() {
    eprintln!("Usage: unhwp text <path>");
    eprintln!();
    eprintln!("Extract plain text from a HWP/HWPX file without network access.");
}
