//! Host-side adapter for versioned task worker processes.

use std::io::{BufReader, BufWriter};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};

use crate::{
    BatchResponse, Invocation, PROTOCOL_VERSION, ProtocolResult, Request, TaskResult, WorkerHello,
    read_message, write_message,
};

pub struct TaskWorker {
    child: Child,
    input: BufWriter<ChildStdin>,
    output: BufReader<ChildStdout>,
    requests: usize,
    task_names: Vec<String>,
}

impl TaskWorker {
    pub fn start(executable: &str, args: &[String], task_name: &str) -> ProtocolResult<Self> {
        let worker = Self::connect(executable, args)?;
        if !worker.supports(task_name) {
            return Err(format!("task worker does not provide {task_name}").into());
        }
        Ok(worker)
    }

    pub fn connect(executable: &str, args: &[String]) -> ProtocolResult<Self> {
        // Let the scheduler finish the active request and send the normal stop frame.
        let mut command = Command::new(executable);
        #[cfg(unix)]
        std::os::unix::process::CommandExt::process_group(&mut command, 0);
        #[cfg(windows)]
        std::os::windows::process::CommandExt::creation_flags(&mut command, 0x0000_0200);
        let mut child = command
            .args(args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()?;
        let input = child.stdin.take().expect("piped worker stdin");
        let output = BufReader::new(child.stdout.take().expect("piped worker stdout"));
        let mut worker = Self {
            child,
            input: BufWriter::new(input),
            output,
            requests: 0,
            task_names: Vec::new(),
        };
        let hello: WorkerHello = read_message(&mut worker.output)?;
        if hello.protocol_version != PROTOCOL_VERSION {
            return Err(format!(
                "task worker protocol version {} does not match required version {PROTOCOL_VERSION}",
                hello.protocol_version
            )
            .into());
        }
        worker.task_names = hello.task_names;
        Ok(worker)
    }

    pub fn supports(&self, task_name: &str) -> bool {
        self.task_names.iter().any(|name| name == task_name)
    }

    pub fn run(&mut self, invocations: &[Invocation]) -> ProtocolResult<Vec<TaskResult>> {
        write_message(&Request::Run { invocations }, &mut self.input)?;
        let BatchResponse { results } = read_message(&mut self.output)?;
        if results.len() != invocations.len() {
            return Err("task worker returned the wrong number of batch results".into());
        }
        if results
            .iter()
            .zip(invocations)
            .any(|(result, call)| !result.matches(call))
        {
            return Err(
                "task worker returned results out of order or for the wrong invocation".into(),
            );
        }
        self.requests += 1;
        Ok(results)
    }

    pub fn requests(&self) -> usize {
        self.requests
    }

    pub fn finish(mut self) -> ProtocolResult<()> {
        write_message(&Request::<&[Invocation]>::Stop, &mut self.input)?;
        if !self.child.wait()?.success() {
            return Err("task worker exited unsuccessfully".into());
        }
        Ok(())
    }
}

impl Drop for TaskWorker {
    fn drop(&mut self) {
        if matches!(self.child.try_wait(), Ok(None)) {
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
    }
}
