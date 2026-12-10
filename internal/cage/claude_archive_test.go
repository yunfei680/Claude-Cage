package cage

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// The guest start installs the archive tool and the managed hooks that run it
// after every Claude turn and at session end, for every account.
func TestClaudeArchiveInstallsToolAndManagedHooks(t *testing.T) {
	skipGuestScriptOnWindows(t)
	if !strings.Contains(componentStartScript(), claudeArchiveScript()) {
		t.Fatal("guest start does not install the archive")
	}
	root := t.TempDir()
	for _, dir := range []string{"usr/local/libexec", "usr/local/bin"} {
		if err := os.MkdirAll(filepath.Join(root, dir), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	// Install below root. The tool's own text names the same paths.
	relocate := strings.NewReplacer("sudo ", "", "/usr/local/", root+"/usr/local/", "/etc/claude-code/", root+"/etc/claude-code/")
	script := relocate.Replace(claudeArchiveScript())
	if out, err := exec.Command("bash", "-euc", script).CombinedOutput(); err != nil {
		t.Fatalf("%v: %s", err, out)
	}

	tool := filepath.Join(root, "usr/local/libexec/claude-archive")
	installed, err := os.ReadFile(tool)
	if err != nil {
		t.Fatal(err)
	}
	if strings.TrimRight(string(installed), "\n") != strings.TrimRight(relocate.Replace(claudeArchive), "\n") {
		t.Fatal("installed archive tool differs from the embedded one")
	}
	if info, err := os.Stat(tool); err != nil || info.Mode().Perm()&0o111 == 0 {
		t.Fatalf("archive tool is not executable: %v", err)
	}
	if target, err := os.Readlink(filepath.Join(root, "usr/local/bin/claude-archive")); err != nil || target != tool {
		t.Fatalf("claude-archive command links to %q: %v", target, err)
	}

	data, err := os.ReadFile(filepath.Join(root, strings.TrimPrefix(claudeArchiveHooksPath, "/")))
	if err != nil {
		t.Fatal(err)
	}
	var managed struct {
		Hooks map[string][]struct {
			Hooks []struct {
				Type    string
				Command string
				Async   bool
			}
		}
	}
	if err := json.Unmarshal(data, &managed); err != nil {
		t.Fatal(err)
	}
	if len(managed.Hooks) != 2 {
		t.Fatalf("hook events = %v", managed.Hooks)
	}
	for _, event := range []string{"Stop", "SessionEnd"} {
		groups := managed.Hooks[event]
		if len(groups) != 1 || len(groups[0].Hooks) != 1 {
			t.Fatalf("%s hooks = %+v", event, groups)
		}
		hook := groups[0].Hooks[0]
		// An absolute command works whatever PATH Claude was started with.
		if hook.Type != "command" || hook.Command != tool+" hook" || !hook.Async {
			t.Fatalf("%s hook = %+v", event, hook)
		}
	}
}
