package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net/http"
	"regexp"
)

const sandboxUsage = "fireworkctl sandbox get [id] | start [--request-id ID] <id> | stop [--runtime-id ID] <id> | workspace delete [--workspace-id ID] <id>"

var sandboxName = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{0,62}$`)

func runSandbox(cfg cliConfig, args []string, out io.Writer) error {
	if len(args) == 0 {
		return usageError(sandboxUsage)
	}
	action, args := args[0], args[1:]
	var key, method string
	switch action {
	case "get":
	case "start":
		key, method = "request_id", "POST"
	case "stop":
		key, method = "runtime_id", "POST"
	case "workspace":
		if len(args) == 0 || args[0] != "delete" {
			return usageError(sandboxUsage)
		}
		args = args[1:]
		key, method = "workspace_id", "DELETE"
	default:
		return usageError(sandboxUsage)
	}
	flags := flag.NewFlagSet("sandbox "+action, flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	var target string
	if key != "" {
		flagName := map[string]string{"start": "request-id", "stop": "runtime-id", "workspace": "workspace-id"}[action]
		flags.StringVar(&target, flagName, "", "original target identity")
		if len(args) > 1 && sandboxName.MatchString(args[0]) {
			args = append(append([]string{}, args[1:]...), args[0])
		}
	}
	if err := flags.Parse(args); err != nil || flags.NArg() > 1 || (action != "get" && flags.NArg() != 1) {
		return usageError(sandboxUsage)
	}
	path := "/sandbox"
	if flags.NArg() == 1 {
		if !sandboxName.MatchString(flags.Arg(0)) {
			return fmt.Errorf("invalid sandbox ID")
		}
		path += "/" + flags.Arg(0)
	}
	cfg.Endpoint, cfg.TokenFile = cfg.SandboxEndpoint, cfg.SandboxTokenFile
	if cfg.Endpoint == "" || cfg.TokenFile == "" {
		return fmt.Errorf("configure sandbox_endpoint and sandbox_token_file")
	}
	client, err := newAPIClient(cfg)
	if err != nil {
		return err
	}
	client.http.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	ctx := context.Background()
	var result json.RawMessage
	if action == "get" {
		if err := client.get(ctx, path, &result); err != nil {
			return err
		}
		return writeOutputJSON(out, result, false)
	}
	if target == "" {
		if action == "start" {
			var id [16]byte
			if _, err := rand.Read(id[:]); err != nil {
				return err
			}
			target = hex.EncodeToString(id[:])
		} else {
			var item struct {
				RuntimeID string `json:"runtime_id"`
				Workspace struct {
					ID string `json:"workspace_id"`
				} `json:"workspace"`
			}
			if err := client.get(ctx, path, &item); err != nil {
				return err
			}
			target = item.RuntimeID
			if action == "workspace" {
				target = item.Workspace.ID
			}
			if target == "" {
				return fmt.Errorf("sandbox has no current %s", key)
			}
		}
	}
	fmt.Fprintf(out, "%s=%s\n", key, target)
	body, err := json.Marshal(map[string]string{key: target})
	if err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, method, client.endpoint+path+"/"+action, bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+client.token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := client.http.Do(req)
	if err != nil {
		return fmt.Errorf("%s=%s: %w", key, target, err)
	}
	defer resp.Body.Close()
	if resp.StatusCode/100 != 2 {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 1024))
		return &httpStatusError{status: resp.StatusCode, body: string(msg)}
	}
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		return fmt.Errorf("%s=%s: %w", key, target, err)
	}
	return writeOutputJSON(out, result, false)
}
