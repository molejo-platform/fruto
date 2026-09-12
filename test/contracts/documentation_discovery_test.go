package contracts

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestDocumentationLocalLinksResolveBoundaries(t *testing.T) {
	executable, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct {
		name        string
		path        string
		contents    string
		wantMissing string
	}{
		{
			name: "authored links resolve while dependencies and plans are excluded",
		},
		{
			name:        "broken authored link is reported",
			path:        "docs/en/broken.md",
			contents:    "[Missing page](missing-authored.md)\n",
			wantMissing: "missing-authored.md",
		},
		{
			name:     "local provider cache is excluded",
			path:     ".local/cache/tofu/provider/README.md",
			contents: "[Provider roadmap](ROADMAP.md)\n",
		},
		{
			name:        "similarly named authored directory is still checked",
			path:        "docs/.local-guide/README.md",
			contents:    "[Missing guide](missing-guide.md)\n",
			wantMissing: "missing-guide.md",
		},
	} {
		t.Run(test.name, func(t *testing.T) {
			root := t.TempDir()
			files := map[string]string{
				"README.md":                      "[Guide](docs/en/guide.md#overview)\n",
				"docs/en/guide.md":               "[Home](../../README.md?view=1#top)\n",
				"docs/plans/draft.md":            "[Draft](missing-draft.md)\n",
				"node_modules/package/README.md": "[Dependency](missing-dependency.md)\n",
			}
			if test.path != "" {
				files[test.path] = test.contents
			}
			for name, contents := range files {
				path := filepath.Join(root, filepath.FromSlash(name))
				if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(path, []byte(contents), 0o600); err != nil {
					t.Fatal(err)
				}
			}
			workingDirectory := filepath.Join(root, "test", "contracts")
			if err := os.MkdirAll(workingDirectory, 0o700); err != nil {
				t.Fatal(err)
			}
			// Run the actual contract against a fixture repository, including expected failures.
			command := exec.Command(executable, "-test.run=^TestDocumentationLocalLinksResolve$")
			command.Dir = workingDirectory
			output, err := command.CombinedOutput()
			if test.wantMissing == "" {
				if err != nil {
					t.Fatalf("documentation check failed: %v\n%s", err, output)
				}
				return
			}
			if err == nil || !strings.Contains(string(output), "links to missing local target \""+test.wantMissing+"\"") {
				t.Fatalf("expected missing target %q, got error %v\n%s", test.wantMissing, err, output)
			}
		})
	}
}
