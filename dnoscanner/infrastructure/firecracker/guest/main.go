package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"time"

	"golang.org/x/sys/unix"
)

const (
	vsockPort  = 5000
	maxMessage = 512 << 20
)

type request struct {
	Command         []string          `json:"command"`
	TimeoutSeconds  float64           `json:"timeout_seconds"`
	MaxOutputBytes  int               `json:"max_output_bytes"`
	MaxArtifacts    int               `json:"max_artifacts"`
	Inputs          map[string][]byte `json:"inputs"`
	Secrets         map[string][]byte `json:"secrets"`
}

type output struct {
	Name string `json:"name"`
	Data []byte `json:"data"`
}

type response struct {
	Status          string   `json:"status"`
	ExitCode        *int     `json:"exit_code"`
	Stdout          []byte   `json:"stdout"`
	Stderr          []byte   `json:"stderr"`
	Outputs         []output `json:"outputs"`
	OutputTruncated bool     `json:"output_truncated"`
	Error           string   `json:"error"`
}

type boundedBuffer struct {
	buffer    bytes.Buffer
	limit     int
	truncated bool
}

func (b *boundedBuffer) Write(payload []byte) (int, error) {
	original := len(payload)
	remaining := b.limit - b.buffer.Len()
	if remaining > 0 {
		if len(payload) > remaining {
			payload = payload[:remaining]
		}
		_, _ = b.buffer.Write(payload)
	}
	if original > remaining {
		b.truncated = true
	}
	return original, nil
}

func main() {
	_ = os.Setenv("PATH", "/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin")
	_ = unix.Mount("proc", "/proc", "proc", 0, "")
	_ = unix.Mount("devtmpfs", "/dev", "devtmpfs", 0, "")
	_ = unix.Mount("tmpfs", "/tmp", "tmpfs", 0, "")
	for _, path := range []string{"/work/inputs", "/work/outputs", "/run/secrets"} {
		_ = os.MkdirAll(path, 0o700)
	}
	fd, err := unix.Socket(unix.AF_VSOCK, unix.SOCK_STREAM|unix.SOCK_CLOEXEC, 0)
	if err != nil {
		exitFailure(err)
	}
	if err := unix.Bind(fd, &unix.SockaddrVM{CID: unix.VMADDR_CID_ANY, Port: vsockPort}); err != nil {
		exitFailure(err)
	}
	if err := unix.Listen(fd, 16); err != nil {
		exitFailure(err)
	}
	for {
		connection, _, err := unix.Accept4(fd, unix.SOCK_CLOEXEC)
		if err != nil {
			continue
		}
		handle(connection)
	}
}

func handle(fd int) {
	file := os.NewFile(uintptr(fd), "vsock")
	defer file.Close()
	var req request
	if err := readJSON(file, &req); err != nil {
		result := response{Status: "failed", Error: "invalid request"}
		_ = writeJSON(file, result)
		return
	}
	result := execute(req)
	_ = writeJSON(file, result)
}

func execute(req request) response {
	result := response{Status: "failed"}
	if len(req.Command) == 0 || req.MaxOutputBytes < 1 || req.MaxArtifacts < 1 {
		result.Error = "invalid command or resource limits"
		return result
	}
	for name, payload := range req.Inputs {
		if filepath.Base(name) != name {
			result.Error = "invalid input filename"
			return result
		}
		if err := writeFile(filepath.Join("/work/inputs", name), payload, 0o600); err != nil {
			result.Error = "cannot write inputs"
			return result
		}
	}
	for name, payload := range req.Secrets {
		if filepath.Base(name) != name {
			result.Error = "invalid secret filename"
			return result
		}
		if err := writeFile(filepath.Join("/run/secrets", name), payload, 0o400); err != nil {
			result.Error = "cannot write secrets"
			return result
		}
	}
	timeout := time.Duration(req.TimeoutSeconds * float64(time.Second))
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	command := exec.CommandContext(ctx, req.Command[0], req.Command[1:]...)
	command.Dir = "/work"
	command.Env = append(os.Environ(),
		"PATH=/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin",
		"DNOSCANNER_INPUT_DIR=/work/inputs",
		"DNOSCANNER_OUTPUT_DIR=/work/outputs",
		"DNOSCANNER_SECRET_DIR=/run/secrets",
	)
	stdout := &boundedBuffer{limit: req.MaxOutputBytes}
	stderr := &boundedBuffer{limit: req.MaxOutputBytes}
	command.Stdout = stdout
	command.Stderr = stderr
	err := command.Run()
	result.Stdout = stdout.buffer.Bytes()
	result.Stderr = stderr.buffer.Bytes()
	result.OutputTruncated = stdout.truncated || stderr.truncated
	if err == nil {
		code := 0
		result.ExitCode = &code
		result.Status = "succeeded"
	} else {
		var exitError *exec.ExitError
		if errors.As(err, &exitError) {
			code := exitError.ExitCode()
			result.ExitCode = &code
		}
		if errors.Is(ctx.Err(), context.DeadlineExceeded) {
			result.Status = "timed_out"
		} else if result.Error == "" {
			result.Error = err.Error()
		}
	}
	outputs, err := collectOutputs(req.MaxArtifacts, req.MaxOutputBytes)
	if err != nil {
		result.Status = "failed"
		result.Error = "invalid output artifacts"
		return result
	}
	result.Outputs = outputs
	return result
}

func collectOutputs(maxArtifacts, maxBytes int) ([]output, error) {
	entries, err := os.ReadDir("/work/outputs")
	if err != nil || len(entries) > maxArtifacts {
		return nil, errors.New("output read failed")
	}
	sort.Slice(entries, func(i, j int) bool { return entries[i].Name() < entries[j].Name() })
	result := make([]output, 0, len(entries))
	for _, entry := range entries {
		info, err := entry.Info()
		if err != nil || !info.Mode().IsRegular() || info.Size() > int64(maxBytes) {
			return nil, errors.New("invalid output")
		}
		payload, err := os.ReadFile(filepath.Join("/work/outputs", entry.Name()))
		if err != nil {
			return nil, err
		}
		result = append(result, output{Name: entry.Name(), Data: payload})
	}
	return result, nil
}

func writeFile(path string, payload []byte, mode os.FileMode) error {
	return os.WriteFile(path, payload, mode)
}

func readJSON(file *os.File, target any) error {
	var size uint32
	if err := binary.Read(file, binary.BigEndian, &size); err != nil {
		return err
	}
	if size == 0 || size > maxMessage {
		return errors.New("invalid message size")
	}
	payload := make([]byte, size)
	if _, err := io.ReadFull(file, payload); err != nil {
		return err
	}
	return json.Unmarshal(payload, target)
}

func writeJSON(file *os.File, value any) error {
	payload, err := json.Marshal(value)
	if err != nil {
		return err
	}
	if err := binary.Write(file, binary.BigEndian, uint32(len(payload))); err != nil {
		return err
	}
	_, err = file.Write(payload)
	return err
}

func exitFailure(err error) {
	_, _ = os.Stderr.WriteString("guest agent: " + err.Error() + "\n")
	os.Exit(1)
}
