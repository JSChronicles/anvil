use serde_json::{Map, Value};
use unicode_general_category::{GeneralCategory, get_general_category};

const ROOT_HELP: &str = include_str!("help/root.txt");
const COMMANDS: [Command; 5] = [
    Command::Run,
    Command::List,
    Command::Validate,
    Command::Results,
    Command::Cache,
];

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Command {
    Run,
    List,
    Validate,
    Results,
    Cache,
}

impl Command {
    pub fn name(self) -> &'static str {
        match self {
            Self::Run => "run",
            Self::List => "list",
            Self::Validate => "validate",
            Self::Results => "results",
            Self::Cache => "cache",
        }
    }

    pub fn python_handler(self) -> &'static str {
        match self {
            Self::Run => {
                "from anvil.cli import _cmd_run, _dispatch_native; _dispatch_native(_cmd_run)"
            }
            Self::List => {
                "from anvil.cli import _cmd_list, _dispatch_native; _dispatch_native(_cmd_list)"
            }
            Self::Validate => {
                "from anvil.cli import _cmd_validate, _dispatch_native; _dispatch_native(_cmd_validate)"
            }
            Self::Cache => {
                "from anvil.cli import _cmd_cache, _dispatch_native; _dispatch_native(_cmd_cache)"
            }
            Self::Results => {
                "from anvil.cli import _cmd_results, _dispatch_native; _dispatch_native(_cmd_results)"
            }
        }
    }

    fn help(self) -> &'static str {
        match self {
            Self::Run => include_str!("help/run.txt"),
            Self::List => include_str!("help/list.txt"),
            Self::Validate => include_str!("help/validate.txt"),
            Self::Cache => include_str!("help/cache.txt"),
            Self::Results => include_str!("help/results.txt"),
        }
    }

    fn options(self) -> &'static [OptionSpec] {
        match self {
            Self::Run => &RUN,
            Self::List => &LIST,
            Self::Validate => &VALIDATE,
            Self::Results => &RESULTS,
            Self::Cache => &CACHE,
        }
    }
}

#[derive(Clone, Copy)]
enum Arity {
    Flag,
    OptionalFlag,
    One,
    ZeroOrMore,
    OneOrMore,
}

#[derive(Clone, Copy)]
struct OptionSpec {
    name: &'static str,
    arity: Arity,
    choices: &'static [&'static str],
    default: Option<&'static str>,
}

const fn option(name: &'static str, arity: Arity) -> OptionSpec {
    OptionSpec {
        name,
        arity,
        choices: &[],
        default: None,
    }
}

const fn choice(
    name: &'static str,
    choices: &'static [&'static str],
    default: Option<&'static str>,
) -> OptionSpec {
    OptionSpec {
        name,
        arity: Arity::One,
        choices,
        default,
    }
}

use Arity::{Flag, One, OneOrMore, OptionalFlag, ZeroOrMore};

const LOG: OptionSpec = choice(
    "log-level",
    &["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
    Some("INFO"),
);
const PROGRESS: OptionSpec = choice("progress", &["auto", "bar", "off"], Some("auto"));
const CONFIG: OptionSpec = option("config-file", OneOrMore);
const INCLUDE: OptionSpec = option("include", OneOrMore);
const EXCLUDE: OptionSpec = option("exclude", OneOrMore);
const CACHE: [OptionSpec; 2] = [option("days", One), option("dry-run", Flag)];
const DRY_RUN: OptionSpec = option("dry-run", OptionalFlag);
const DEPENDENCIES: OptionSpec = choice("dependencies", &["auto", "check", "off"], None);
const BENCHMARK: OptionSpec = option("benchmark", Flag);
const TASKS: OptionSpec = option("tasks", ZeroOrMore);
const PROCESSORS: OptionSpec = option("processors", ZeroOrMore);

const RUN: [OptionSpec; 9] = [
    CONFIG,
    INCLUDE,
    EXCLUDE,
    LOG,
    PROGRESS,
    DEPENDENCIES,
    choice("engine", &["python", "rust"], Some("python")),
    DRY_RUN,
    BENCHMARK,
];
const LIST: [OptionSpec; 5] = [
    LOG,
    TASKS,
    PROCESSORS,
    option("providers", Flag),
    option("detail", Flag),
];
const VALIDATE: [OptionSpec; 10] = [
    LOG,
    DEPENDENCIES,
    TASKS,
    PROCESSORS,
    option("providers", ZeroOrMore),
    option("auth", Flag),
    option("quiet", Flag),
    CONFIG,
    INCLUDE,
    EXCLUDE,
];
const RESULTS: [OptionSpec; 20] = [
    LOG,
    PROGRESS,
    DEPENDENCIES,
    option("results-file", OneOrMore),
    option("status", One),
    choice("type", &["entity", "task"], None),
    option("target", One),
    option("entity", One),
    option("region", One),
    option("task", One),
    option("fields", One),
    option("limit", One),
    option("json", Flag),
    option("jsonl", Flag),
    option("rerun", Flag),
    DRY_RUN,
    BENCHMARK,
    option("results-dir", One),
    option("processor", One),
    option("output", One),
];

pub enum Parsed {
    Help(&'static str),
    Version,
    Dispatch(Command, Map<String, Value>),
}

pub struct ArgumentError {
    command: Option<Command>,
    message: String,
}

impl ArgumentError {
    pub fn text(&self) -> String {
        let help = self.command.map_or(ROOT_HELP, Command::help);
        let usage = help
            .lines()
            .take_while(|line| !line.is_empty())
            .collect::<Vec<_>>()
            .join("\n");
        let program = self.command.map_or_else(
            || "anvil".into(),
            |command| format!("anvil {}", command.name()),
        );
        format!("{usage}\n{program}: error: {}\n", self.message)
    }
}

fn error(command: Option<Command>, message: impl Into<String>) -> ArgumentError {
    ArgumentError {
        command,
        message: message.into(),
    }
}

pub fn parse(args: &[&str], standalone: bool) -> Result<Parsed, ArgumentError> {
    let mut extras = Vec::new();
    let mut options = true;
    for (index, &arg) in args.iter().enumerate() {
        if options && arg == "--" {
            options = false;
        } else if options && is_option(arg) {
            let (name, attached) = split_option(arg);
            match name {
                "-h" => return immediate(None, "-h/--help", attached, Parsed::Help(ROOT_HELP)),
                _ if name.starts_with("--") && "--help".starts_with(name) => {
                    return immediate(None, "-h/--help", attached, Parsed::Help(ROOT_HELP));
                }
                _ if name.starts_with("--") && "--version".starts_with(name) => {
                    return immediate(None, "--version", attached, Parsed::Version);
                }
                _ => extras.push(arg),
            }
        } else {
            let Some(command) = COMMANDS
                .iter()
                .copied()
                .find(|command| command.name() == arg)
            else {
                return Err(error(
                    None,
                    format!(
                        "argument command: invalid choice: {} (choose from {})",
                        repr(arg),
                        display_choices(&COMMANDS.map(Command::name))
                    ),
                ));
            };
            return parse_command(command, &args[index + 1..], extras, standalone);
        }
    }
    if !extras.is_empty() {
        return Err(unrecognized(&extras));
    }
    Err(error(None, "the following arguments are required: command"))
}

fn parse_command<'a>(
    command: Command,
    args: &[&'a str],
    mut extras: Vec<&'a str>,
    standalone: bool,
) -> Result<Parsed, ArgumentError> {
    let specs = command.options();
    let mut values: Map<String, Value> = specs
        .iter()
        .map(|spec| {
            let value = match spec.default {
                Some(default) => Value::from(default),
                None if matches!(spec.arity, Flag) => Value::Bool(false),
                None => Value::Null,
            };
            (key(spec.name), value)
        })
        .collect();
    if standalone && command == Command::Run {
        values.insert("engine".into(), Value::from("rust"));
    } else if command == Command::Run {
        values.insert("auto_engine".into(), Value::Bool(true));
    }

    let mut cursor = 0;
    while cursor < args.len() {
        let token = args[cursor];
        cursor += 1;
        if token == "--" {
            extras.push(token);
            extras.extend_from_slice(&args[cursor..]);
            break;
        }
        if !is_option(token) {
            extras.push(token);
            continue;
        }
        let (name, attached) = split_option(token);
        let spec = if name == "-h" {
            return immediate(
                Some(command),
                "-h/--help",
                attached,
                Parsed::Help(command.help()),
            );
        } else if let Some(long) = name.strip_prefix("--") {
            let exact = specs.iter().find(|spec| spec.name == long);
            if let Some(spec) = exact {
                Some(spec)
            } else {
                let help = "help".starts_with(long);
                let candidates: Vec<_> = specs
                    .iter()
                    .filter(|spec| spec.name.starts_with(long))
                    .collect();
                if candidates.len() + usize::from(help) > 1 {
                    let choices = help
                        .then_some("--help".to_owned())
                        .into_iter()
                        .chain(candidates.iter().map(|spec| format!("--{}", spec.name)))
                        .collect::<Vec<_>>()
                        .join(", ");
                    return Err(error(
                        Some(command),
                        format!("ambiguous option: {token} could match {choices}"),
                    ));
                }
                if help {
                    return immediate(
                        Some(command),
                        "-h/--help",
                        attached,
                        Parsed::Help(command.help()),
                    );
                }
                candidates.first().copied()
            }
        } else {
            None
        };
        let Some(spec) = spec else {
            extras.push(token);
            continue;
        };
        let value = read_option(command, spec, attached, args, &mut cursor)?;
        if let Some(other) = opposite(spec.name)
            && supplied(&values, other)
        {
            return Err(error(
                Some(command),
                format!(
                    "argument --{}: not allowed with argument --{other}",
                    spec.name
                ),
            ));
        }
        if spec.name == "engine" {
            values.remove("auto_engine");
        }
        values.insert(key(spec.name), value);
    }

    if command == Command::Cache {
        const OPERATIONS: [&str; 3] = ["clean", "refresh", "gc"];
        let index = extras
            .iter()
            .position(|value| !is_option(value))
            .ok_or_else(|| {
                error(
                    Some(command),
                    "the following arguments are required: operation",
                )
            })?;
        let operation = extras.remove(index);
        if !OPERATIONS.contains(&operation) {
            return Err(error(
                Some(command),
                format!(
                    "argument operation: invalid choice: {} (choose from {})",
                    repr(operation),
                    display_choices(&OPERATIONS)
                ),
            ));
        }
        values.insert("operation".into(), Value::from(operation));
        values.insert("log_level".into(), Value::from("INFO"));
    }
    if command == Command::Run && !supplied(&values, "config-file") {
        return Err(error(
            Some(command),
            "the following arguments are required: --config-file",
        ));
    }
    if !extras.is_empty() {
        return Err(unrecognized(&extras));
    }
    validate(command, &values)?;
    values.insert("command".into(), Value::from(command.name()));
    Ok(Parsed::Dispatch(command, values))
}

fn read_option(
    command: Command,
    spec: &OptionSpec,
    attached: Option<&str>,
    args: &[&str],
    cursor: &mut usize,
) -> Result<Value, ArgumentError> {
    let fail = |message: &str| {
        error(
            Some(command),
            format!("argument --{}: {message}", spec.name),
        )
    };
    if matches!(spec.arity, Flag | OptionalFlag) {
        if let Some(value) = attached {
            return Err(fail(&format!("ignored explicit argument {}", repr(value))));
        }
        return Ok(Value::Bool(true));
    }
    if matches!(spec.arity, One) {
        let value = if let Some(value) = attached {
            value
        } else {
            let value = args
                .get(*cursor)
                .copied()
                .filter(|arg| !is_option(arg))
                .ok_or_else(|| fail("expected one argument"))?;
            *cursor += 1;
            value
        };
        if !spec.choices.is_empty() && !spec.choices.contains(&value) {
            return Err(fail(&format!(
                "invalid choice: {} (choose from {})",
                repr(value),
                display_choices(spec.choices)
            )));
        }
        return if matches!(spec.name, "limit" | "days") {
            positive_int(value).map(Value::from).map_err(fail)
        } else {
            Ok(Value::from(value))
        };
    }
    let values = if let Some(value) = attached {
        vec![Value::from(value)]
    } else {
        let start = *cursor;
        while args.get(*cursor).is_some_and(|arg| !is_option(arg)) {
            *cursor += 1;
        }
        args[start..*cursor]
            .iter()
            .copied()
            .map(Value::from)
            .collect()
    };
    if values.is_empty() && matches!(spec.arity, OneOrMore) {
        return Err(fail("expected at least one argument"));
    }
    Ok(Value::Array(values))
}

fn validate(command: Command, values: &Map<String, Value>) -> Result<(), ArgumentError> {
    let fail = |message| Err(error(Some(command), message));
    if command == Command::Cache && supplied(values, "days") && values["operation"] != "gc" {
        return fail("--days requires cache gc".into());
    }
    if supplied(values, "dependencies") {
        if command == Command::Results && !supplied(values, "rerun") {
            return fail("--dependencies requires --rerun".into());
        }
        if command == Command::Validate
            && !supplied(values, "auth")
            && !(values["dependencies"] == "check" && supplied(values, "config-file"))
        {
            return fail("--dependencies requires --auth".into());
        }
    }
    if command == Command::List {
        let selectors = selected(values, &["tasks", "processors", "providers"]);
        if selectors.len() > 1 {
            return fail(format!("{} cannot be used together", selectors.join(", ")));
        }
        let detail = supplied(values, "detail");
        let names = values
            .get("tasks")
            .and_then(Value::as_array)
            .or_else(|| values.get("processors").and_then(Value::as_array));
        if detail && supplied(values, "providers") {
            return fail("--detail cannot be used with --providers".into());
        }
        if detail && names.is_some_and(|names| names.len() != 1) {
            return fail("--detail requires exactly one task or processor name".into());
        }
        if !detail && names.is_some_and(|names| !names.is_empty()) {
            return fail("task and processor names require --detail".into());
        }
        if selectors.is_empty() {
            return fail("One of --tasks, --processors, or --providers is required.".into());
        }
    }
    if command == Command::Validate && supplied(values, "auth") && !supplied(values, "config-file")
    {
        return fail("--config-file is required with --auth".into());
    }
    if command == Command::Results {
        if supplied(values, "rerun") {
            let rejected = selected(
                values,
                &[
                    "type",
                    "fields",
                    "limit",
                    "json",
                    "jsonl",
                    "results-dir",
                    "processor",
                    "output",
                ],
            );
            if !rejected.is_empty() {
                return fail(format!(
                    "{} cannot be used with --rerun",
                    rejected.join(", ")
                ));
            }
        }
        if supplied(values, "processor") {
            if !supplied(values, "results-dir") {
                return fail("--results-dir is required with --processor".into());
            }
            let rejected = selected(
                values,
                &[
                    "rerun",
                    "results-file",
                    "type",
                    "status",
                    "target",
                    "entity",
                    "region",
                    "task",
                    "fields",
                    "limit",
                    "json",
                    "jsonl",
                    "benchmark",
                    "dry-run",
                ],
            );
            if !rejected.is_empty() {
                return fail(format!(
                    "{} cannot be used with --processor",
                    rejected.join(", ")
                ));
            }
        } else if let Some(flag) = ["results-dir", "output"]
            .into_iter()
            .find(|flag| supplied(values, flag))
        {
            return fail(format!("--{flag} requires --processor"));
        }
    }
    Ok(())
}

fn selected(values: &Map<String, Value>, options: &[&str]) -> Vec<String> {
    options
        .iter()
        .filter(|name| supplied(values, name))
        .map(|name| format!("--{name}"))
        .collect()
}

fn supplied(values: &Map<String, Value>, name: &str) -> bool {
    values
        .get(&key(name))
        .is_some_and(|value| !matches!(value, Value::Null | Value::Bool(false)))
}

fn key(name: &str) -> String {
    name.replace('-', "_")
}

fn opposite(name: &str) -> Option<&'static str> {
    match name {
        "include" => Some("exclude"),
        "exclude" => Some("include"),
        "json" => Some("jsonl"),
        "jsonl" => Some("json"),
        _ => None,
    }
}

fn split_option(token: &str) -> (&str, Option<&str>) {
    if let Some(short_tail) = token.strip_prefix("-h").filter(|tail| !tail.is_empty()) {
        return (
            "-h",
            Some(short_tail.strip_prefix('=').unwrap_or(short_tail)),
        );
    }
    token
        .split_once('=')
        .map_or((token, None), |(name, value)| (name, Some(value)))
}

fn is_option(arg: &str) -> bool {
    if let Some(digits) = arg.strip_prefix('-') {
        !digits.is_empty()
            && !split_option(arg).0.contains(' ')
            && digits
                .strip_prefix('.')
                .unwrap_or(digits)
                .chars()
                .next()
                .and_then(decimal_digit)
                .is_none()
    } else {
        false
    }
}

fn positive_int(input: &str) -> Result<String, &'static str> {
    let input = input.trim();
    let negative = input.starts_with('-');
    let unsigned = input.strip_prefix(['+', '-']).unwrap_or(input);
    let parts: Option<Vec<String>> = unsigned
        .split('_')
        .map(|part| {
            if part.is_empty() {
                return None;
            }
            part.chars().map(decimal_digit).collect()
        })
        .collect();
    let digits = parts.ok_or("must be an integer")?.concat();
    let digits = digits.trim_start_matches('0');
    if negative || digits.is_empty() {
        return Err("must be greater than or equal to 1");
    }
    Ok(digits.to_owned())
}

fn decimal_digit(character: char) -> Option<char> {
    if character.is_ascii_digit() {
        return Some(character);
    }
    if get_general_category(character) != GeneralCategory::DecimalNumber {
        return None;
    }
    let code = u32::from(character);
    let mut start = code;
    while char::from_u32(start - 1)
        .is_some_and(|previous| get_general_category(previous) == GeneralCategory::DecimalNumber)
    {
        start -= 1;
    }
    char::from_digit((code - start) % 10, 10)
}

fn display_choices(choices: &[&str]) -> String {
    if crate::python::quotes_choices() {
        choices
            .iter()
            .map(|choice| repr(choice))
            .collect::<Vec<_>>()
            .join(", ")
    } else {
        choices.join(", ")
    }
}

fn repr(value: &str) -> String {
    let quote = if value.contains('\'') && !value.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut rendered = String::from(quote);
    for character in value.chars() {
        match character {
            '\n' => rendered.push_str("\\n"),
            '\r' => rendered.push_str("\\r"),
            '\t' => rendered.push_str("\\t"),
            '\\' => rendered.push_str("\\\\"),
            character if character == quote => {
                rendered.push('\\');
                rendered.push(character);
            }
            character if character.is_ascii_control() => {
                rendered.push_str(&format!("\\x{:02x}", u32::from(character)))
            }
            character => rendered.push(character),
        }
    }
    rendered.push(quote);
    rendered
}

fn immediate(
    command: Option<Command>,
    flag: &str,
    attached: Option<&str>,
    parsed: Parsed,
) -> Result<Parsed, ArgumentError> {
    if let Some(value) = attached {
        Err(error(
            command,
            format!("argument {flag}: ignored explicit argument {}", repr(value)),
        ))
    } else {
        Ok(parsed)
    }
}

fn unrecognized(extras: &[&str]) -> ArgumentError {
    error(
        None,
        format!("unrecognized arguments: {}", extras.join(" ")),
    )
}
