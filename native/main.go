// codexmr-filter runs Magpie's masking pipeline over a private pair of pipes.
// Build inside the pinned Magpie source tree with native/build.py.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"time"

	"github.com/yetone/magpie/internal/appdir"
	"github.com/yetone/magpie/internal/gwmw"
	"github.com/yetone/magpie/internal/masking"
	"github.com/yetone/magpie/internal/pii"
	"github.com/yetone/magpie/internal/redact"
	"github.com/yetone/magpie/internal/settings"
)

// One worker per Codex launch, one writer per active upstream response.
// The client closes a stream even when the user cancels a generation.
type command struct {
	Body   json.RawMessage `json:"body"`
	Focus  string          `json:"focus"`
	ID     uint64          `json:"id"`
	Chunk  []byte          `json:"chunk"`
	Stream bool            `json:"stream"`
	End    bool            `json:"end"`
}
type reply struct {
	Body    json.RawMessage `json:"body,omitempty"`
	ID      uint64          `json:"id,omitempty"`
	Chunk   []byte          `json:"chunk,omitempty"`
	Model   bool            `json:"model,omitempty"`
	Found   bool            `json:"found,omitempty"`
	Unread  int             `json:"unread,omitempty"`
	Blocked bool            `json:"blocked,omitempty"`
}

type output struct {
	bytes.Buffer
	header http.Header
}

func (out *output) Header() http.Header { return out.header }
func (out *output) WriteHeader(int)     {}

type response struct {
	out    output
	writer *redact.Writer
	sent   map[string]bool
}

var token = regexp.MustCompile(`\{\{[A-Z][A-Z0-9_]*_[a-z0-9]+\}\}`)

func mask(body json.RawMessage, focus string) (reply, *response) {
	// Limit optional inference, never the deterministic rules. Don't pin
	// partial model results to a route when resuming long histories.
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	m := masking.Masker{}
	if focus != "" {
		m.TextHitsContext(ctx, focus)
	}
	ctx, unread := masking.WithUnread(ctx)
	masked, hits := m.JSONHitsContext(ctx, body)
	if gwmw.Blocks(hits) {
		return reply{Blocked: true}, nil
	}
	r := reply{Unread: unread(), Model: pii.Of(pii.AstrLinkGuard).Now().Running}
	if bytes.Equal(masked, body) {
		return r, nil
	}
	sent := make(map[string]bool)
	for _, hit := range hits {
		if hit.Action == "" {
			sent[hit.Placeholder] = true
		}
		r.Found = r.Found || hit.By == redact.ByModel
	}
	// A named tool argument or a re-masked signed part can be changed
	// without a Hit. Include only placeholders introduced on this request.
	for _, p := range token.FindAll(masked, -1) {
		if !sent[string(p)] && !bytes.Contains(body, p) {
			sent[string(p)] = true
		}
	}
	r.Body = masked
	return r, &response{sent: sent}
}

func (s *response) restore(c command) reply {
	if s.writer == nil {
		s.out.header = make(http.Header)
		if c.Stream {
			s.out.header.Set("Content-Type", "text/event-stream")
		} else {
			s.out.header.Set("Content-Type", "application/json")
		}
		s.writer = redact.NewWriter(&s.out)
	}
	s.out.Reset()
	if len(c.Chunk) != 0 {
		if _, err := s.writer.Write(c.Chunk); err != nil {
			return reply{Blocked: true}
		}
	}
	if c.End {
		s.writer.Finish()
	}
	// Magpie knows prior turns. A reply must never be able to introduce a
	// value that was only sent in another request.
	for p := range s.writer.Put() {
		if !s.sent[p] {
			return reply{Blocked: true}
		}
	}
	return reply{Chunk: s.out.Bytes()}
}

func main() {
	log.SetOutput(io.Discard)
	// The launcher supplies just the masking settings over the private pipe.
	// All Magpie configuration writes stay inside the temporary HOME.
	in, out := json.NewDecoder(os.Stdin), json.NewEncoder(os.Stdout)
	out.SetEscapeHTML(false)
	var cfg settings.Settings
	if in.Decode(&cfg) != nil || !cfg.Redact {
		os.Exit(1)
	}
	checked, err := redact.CheckRules(cfg.RedactRules)
	if err != nil || len(checked) == 0 {
		os.Exit(1)
	}
	cfg.RedactRules = checked
	cfg.RedactModelName = pii.AstrLinkGuard
	cfg.RedactModelAuto = !cfg.RedactModelOff
	if settings.Save(cfg) != nil || !settings.Shared().Redact {
		os.Exit(1)
	}
	redact.SetKeyPath(filepath.Join(appdir.Cache(), "redact.key"))
	if out.Encode(reply{}) != nil {
		return
	}
	var id uint64
	active := make(map[uint64]*response)
	for {
		var c command
		if err := in.Decode(&c); err != nil {
			return
		}
		var r reply
		if c.Body != nil {
			var s *response
			r, s = mask(c.Body, c.Focus)
			if s != nil {
				id++
				active[id], r.ID = s, id
			}
		} else if s := active[c.ID]; s != nil {
			r = s.restore(c)
			if c.End {
				delete(active, c.ID)
			}
		} else {
			r.Blocked = true
		}
		if out.Encode(r) != nil {
			return
		}
	}
}
