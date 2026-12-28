mod arguments;
mod artifacts;
mod extensions;
mod logging;
mod profiles;
mod progress;
mod python;
mod render;
mod rerun;
mod results;
mod schema;
mod standalone;

use std::env;
use std::error::Error;
use std::io;
use std::process::{self, Command};

use arguments::Parsed;

fn main() {
    let raw_args: Vec<_> = env::args_os().skip(1).collect();
    if let [operation] = raw_args.as_slice()
        && let Some(operation) = operation.to_str()
        && run_operation(operation)
    {
        return;
    }
    let (python, version, args) = if raw_args.first().is_some_and(|arg| arg == "--python-bridge") {
        let [_, python, version, args @ ..] = raw_args.as_slice() else {
            eprintln!("Usage: anvil --python-bridge PYTHON PACKAGE_VERSION [ANVIL_ARGS ...]");
            process::exit(2);
        };
        (
            Some(python.clone()),
            version.to_string_lossy().into_owned(),
            args,
        )
    } else {
        (
            env::var_os("ANVIL_PYTHON").filter(|path| !path.is_empty()),
            env!("ANVIL_PROJECT_VERSION").to_owned(),
            raw_args.as_slice(),
        )
    };
    if let [command, rest @ ..] = args
        && command == "build-components"
    {
        match rest {
            [flag, path] if flag == "--output" && !path.is_empty() => {
                if let Err(error) = extensions::export(std::path::Path::new(path)) {
                    eprintln!("anvil: {error}");
                    process::exit(1);
                }
            }
            [flag] if flag == "-h" || flag == "--help" => {
                println!("usage: anvil build-components --output DIRECTORY")
            }
            _ => {
                eprintln!("usage: anvil build-components --output DIRECTORY");
                process::exit(2);
            }
        }
        return;
    }
    let mut bridge = python.map(python::bridge);
    let standalone = bridge.is_none() && python::installed_environment().is_none();
    if let Some(text_args) = args
        .iter()
        .map(|arg| arg.to_str())
        .collect::<Option<Vec<_>>>()
    {
        match arguments::parse(&text_args, standalone) {
            Ok(Parsed::Help(help)) => {
                print!("{}", console_text(help));
                if standalone {
                    println!(
                        "  build-components --output DIRECTORY    Export compiled folder components"
                    );
                    print!(
                        "{}",
                        console_text(
                            "\nStandalone mode uses the Rust scheduler by default. Native workflows run without Python.\nPython plugins use ANVIL_PYTHON, a virtual environment or an Anvil installation on PATH.\n"
                        )
                    );
                }
                return;
            }
            Ok(Parsed::Version) => {
                print!("{}", console_text(&format!("anvil {version}\n")));
                return;
            }
            Ok(Parsed::Dispatch(handler, values)) => {
                let request = serde_json::Value::Object(values);
                if (handler == arguments::Command::Run || request["rerun"] == true)
                    && let Err(error) = anvil_cancellation::install()
                {
                    eprintln!("Could not install interrupt handler: {error}");
                    process::exit(1);
                }
                let native = standalone::can_plan(handler, &request);
                if bridge.is_none()
                    && (!native
                        || (handler == arguments::Command::Validate
                            && request["config_file"].is_array()
                            && ["tasks", "processors", "providers"]
                                .iter()
                                .any(|key| !request[*key].is_null())))
                {
                    bridge = python::discover();
                }
                if let Some(command) = &mut bridge {
                    command.args(["-c", handler.python_handler()]).args(args);
                    command.env("ANVIL_CLI_ARGUMENTS", request.to_string());
                    if !native && let Err(error) = extensions::prepare_python(command, &request) {
                        eprintln!("anvil: {error}");
                        process::exit(1);
                    }
                }
                if bridge.is_none() || native {
                    let quiet = request["quiet"] == true;
                    let terminal = logging::configure(&request);
                    match standalone::execute(handler, request, bridge.as_mut()) {
                        Ok(true) => return,
                        Ok(false) => (),
                        Err(error) if !quiet => logging::failure(&format!("anvil: {error}")),
                        Err(_) => (),
                    }
                    drop(terminal);
                    if anvil_cancellation::requested() {
                        process::exit(130);
                    }
                    process::exit(1);
                }
            }
            Err(error) => {
                eprint!("{}", console_text(&error.text()));
                process::exit(2);
            }
        }
    } else if let Some(command) = &mut bridge {
        // Python can preserve Unix path bytes that have no UTF-8 representation.
        command.args(["-m", "anvil.cli"]).args(args);
    } else {
        eprintln!("anvil: arguments must be UTF-8 in standalone mode");
        process::exit(2);
    }
    let Some(mut command) = bridge else {
        return;
    };
    let error = run_python(&mut command);
    eprintln!("anvil: could not start the Python runtime: {error}");
    process::exit(1);
}

fn console_text(text: &str) -> std::borrow::Cow<'_, str> {
    if cfg!(windows) {
        text.replace("\r\n", "\n").replace('\n', "\r\n").into()
    } else {
        text.into()
    }
}

fn run_operation(operation: &str) -> bool {
    let result: Result<(), Box<dyn Error>> = match operation {
        "--query-results" => results::query_stdin(),
        "--render-results" => render::render_stdin().map_err(Into::into),
        "--plan-rerun" => rerun::plan_stdin(),
        "--validate-schema" => schema::validate_stdin().map(|valid| {
            if !valid {
                process::exit(1);
            }
            println!("valid");
        }),
        _ => return false,
    };
    if let Err(error) = result {
        eprintln!("anvil: {operation} failed: {error}");
        process::exit(2);
    }
    true
}

#[cfg(unix)]
fn run_python(command: &mut Command) -> io::Error {
    use std::os::unix::process::CommandExt;

    command.exec()
}

#[cfg(not(unix))]
fn run_python(command: &mut Command) -> io::Error {
    match command.status() {
        Ok(status) => process::exit(status.code().unwrap_or(1)),
        Err(error) => error,
    }
}
