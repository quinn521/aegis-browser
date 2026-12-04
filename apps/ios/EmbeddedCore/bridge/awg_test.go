package embeddedcore

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"
)

func TestAWGProfileRejectsExtraPeersAndHostConfiguration(t *testing.T) {
	key := base64.StdEncoding.EncodeToString([]byte(strings.Repeat("a", 32)))
	profile := "[Interface]\nPrivateKey=" + key + "\nAddress=10.0.0.2/32\nDNS=10.0.0.1\nJc=4\n" +
		"[Peer]\nPublicKey=" + key + "\nEndpoint=peer.example:51820\nAllowedIPs=0.0.0.0/0\n"
	if !ValidateAWGProfile(profile) {
		t.Fatal("single peer should be admitted")
	}
	for _, invalid := range []string{
		profile + "[Peer]\n", strings.Replace(profile, "Jc=4", "PostUp=unused", 1),
		strings.Replace(profile, "Jc=4", "ListenPort=10000", 1), profile + "AllowedIPs=::/0\n",
		strings.Replace(profile, "Jc=4\n", "", 1),
	} {
		if ValidateAWGProfile(invalid) {
			t.Fatal("invalid configuration admitted")
		}
	}
}

// Run with account-entitlement-fixture.py --awg-file and a dedicated test peer.
func TestOperatorAccountAWGHandshake(t *testing.T) {
	const fixture = "TEST_RUNNER_AEGIS_S1_FIXTURE_"
	if os.Getenv(fixture+"AWG_WEB") != "YES" {
		t.Skip("requires a provisioned AWG peer")
	}
	origin, err := url.Parse(os.Getenv(fixture + "ORIGIN"))
	if err != nil || origin.Scheme != "http" || origin.Hostname() != "127.0.0.1" {
		t.Fatal("invalid local account fixture")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, origin.JoinPath("v1/me/awg-routes").String(), nil)
	if err != nil {
		t.Fatal("invalid fixture request")
	}
	req.Header.Set("Authorization", "Bearer "+os.Getenv(fixture+"D"))
	client := http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal("account fixture unavailable")
	}
	defer resp.Body.Close()
	var grant struct {
		AccountID string
		Nodes     []string
	}
	if resp.StatusCode != 200 || json.NewDecoder(resp.Body).Decode(&grant) != nil || grant.AccountID != "D" || len(grant.Nodes) != 1 {
		t.Fatal("expected one session-scoped AWG profile")
	}
	config, err := json.Marshal(map[string]string{"aegisAWGProfile": grant.Nodes[0]})
	if err != nil {
		t.Fatal("invalid grant")
	}
	runtime := NewRuntime()
	if err := runtime.Start(string(config)); err != nil {
		t.Fatal("could not start AWG runtime")
	}
	defer runtime.Stop()
	conn, err := runtime.awg.dial(ctx, "tcp", "example.com:443")
	if err != nil {
		t.Fatal("could not reach HTTPS origin through peer")
	}
	defer conn.Close()
	state, err := runtime.awg.engine.IpcGet()
	if err != nil {
		t.Fatal("could not read handshake time")
	}
	for _, line := range strings.Split(state, "\n") {
		if raw, ok := strings.CutPrefix(line, "last_handshake_time_sec="); ok {
			sec, err := strconv.ParseInt(raw, 10, 64)
			if err == nil && sec >= time.Now().Add(-time.Minute).Unix() {
				t.Log("confirmed a fresh AWG handshake")
				return
			}
		}
	}
	t.Fatal("no fresh handshake")
}
