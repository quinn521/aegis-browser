//go:build !android

package embeddedcore

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

func fixtureAWGProfile() string {
	key := base64.StdEncoding.EncodeToString([]byte(strings.Repeat("a", 32)))
	return "[Interface]\nPrivateKey=" + key + "\nAddress=10.0.0.2/32\nDNS=10.0.0.1\nJc=4\n" +
		"[Peer]\nPublicKey=" + key + "\nEndpoint=peer.example:51820\nAllowedIPs=0.0.0.0/0\n"
}

func TestAWGProfileKeepaliveRanges(t *testing.T) {
	base := fixtureAWGProfile()
	fields := []struct {
		name  string
		wire  string
		peer  bool
		apply func(string) string
	}{
		{"PersistentKeepalive", "persistent_keepalive_interval", true, func(v string) string {
			return base + "PersistentKeepalive=" + v + "\n"
		}},
		{"KeepaliveTimeout", "keepalive_timeout", false, func(v string) string {
			return strings.Replace(base, "Jc=4\n", "Jc=4\nKeepaliveTimeout="+v+"\n", 1)
		}},
	}
	cases := []struct {
		name  string
		value string
		valid bool
	}{
		{"zero", "0", true},
		{"single", "25", true},
		{"range", "15-30", true},
		{"empty", "", false},
		{"alpha", "abc", false},
		{"spaces", "15 - 30", false},
		{"plus", "+25", false},
		{"negative", "-5", false},
		{"missing_hi", "15-", false},
		{"missing_lo", "-30", false},
		{"extra_dash", "1-2-3", false},
		{"hex", "0x10", false},
		{"descending", "30-15", false},
		{"single above uint16 max", "65536", true},
		{"range above uint16 max", "15-65536", true},
		{"overflow_u32", "4294967296", false},
		{"overflow_u32_range", "15-4294967296", false},
	}
	for _, f := range fields {
		for _, tc := range cases {
			t.Run(f.name+"/"+tc.name, func(t *testing.T) {
				profile := f.apply(tc.value)
				if got := ValidateAWGProfile(profile); got != tc.valid {
					t.Fatalf("ValidateAWGProfile(%s=%q) = %v, want %v", f.name, tc.value, got, tc.valid)
				}
				if !tc.valid {
					return
				}
				parsed, err := parseAWG(profile)
				if err != nil {
					t.Fatalf("parseAWG(%s=%q) = %v", f.name, tc.value, err)
				}
				lines := parsed.device
				if f.peer {
					lines = parsed.peer
				}
				if !slices.Contains(lines, f.wire+"="+tc.value) {
					t.Fatalf("missing %s=%s in %v", f.wire, tc.value, lines)
				}
			})
		}
	}
	if !ValidateAWGProfile(base + "PersistentKeepalive=65535\n") {
		t.Fatal("PersistentKeepalive=65535 should be admitted")
	}
}

func TestAWGProfileRejectsExtraPeersAndHostConfiguration(t *testing.T) {
	profile := fixtureAWGProfile()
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

func TestAWGHandshakeAllocationBudget(t *testing.T) {
	// 40 * 1500 bytes of junk, one reserved datagram and three templates.
	atLimit := "Jc=40\nJmax=1500\nI1=<r 1700>\nI2=<rc 1700>\nI3=<b 0x1234><t><d><ds><dz 10><rd 420>"
	for _, tc := range []struct {
		name, fields string
		want         bool
	}{
		{"exact budget", atLimit, true},
		{"over budget by one", strings.Replace(atLimit, "rd 420", "rd 421", 1), false},
		{"packet count cap", "Jc=65", false},
		{"packet size cap", "Jmax=1701", false},
		{"inverted range", "Jmin=2\nJmax=1", false},
		{"invalid count", "Jc=-1", false},
		{"oversized numeric field", "Jmax=65536", false},
		{"oversized template", "I1=<r 1600><rc 101>", false},
		{"unknown template directive", "I5=<unknown>", false},
		{"init padding cap", "S1=1553", false},
		{"response padding cap", "S2=1609", false},
		{"cookie padding cap", "S3=1637", false},
		{"transport capacity", "S4=388", true},
		{"transport overflow", "S4=389", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			profile := strings.Replace(fixtureAWGProfile(), "Jc=4", tc.fields, 1)
			if got := ValidateAWGProfile(profile); got != tc.want {
				t.Errorf("admitted=%v, want %v", got, tc.want)
			}
		})
	}
}

func TestAWGWebRouteRequiresTunnelDNS(t *testing.T) {
	profile := fixtureAWGProfile()
	for _, bad := range []string{
		strings.Replace(profile, "DNS=10.0.0.1\n", "", 1),
		strings.Replace(profile, "DNS=10.0.0.1", "DNS=fd00::1", 1),
		strings.Replace(profile, "0.0.0.0/0", "10.20.0.0/16", 1),
	} {
		if ValidateAWGProfile(bad) {
			t.Fatal("admitted profile without a routed DNS address")
		}
	}
	mixed := strings.Replace(profile, "DNS=10.0.0.1", "DNS=fd00::1,10.0.0.1", 1)
	got, err := parseAWG(mixed)
	if err != nil || !slices.Equal(got.dns, []netip.Addr{netip.MustParseAddr("10.0.0.1")}) {
		t.Fatal("expected reachable IPv4 DNS only")
	}
	ipv6 := strings.NewReplacer("10.0.0.2/32", "fd00::2/128", "10.0.0.1", "fd00::1", "0.0.0.0/0", "::/0").Replace(profile)
	if !ValidateAWGProfile(ipv6) {
		t.Fatal("rejected routed IPv6 DNS")
	}
}

func TestAWGInterfaceAddressUniqueness(t *testing.T) {
	for _, tc := range []struct {
		addresses string
		valid     bool
	}{
		{"10.0.0.2/32, 10.0.0.2/32", false},
		{"10.0.0.2/24, 10.0.0.2/32", false},
		{"10.0.0.2/32, ::ffff:10.0.0.2/128", false},
		{"10.0.0.2/32, fd00::1/64, fd00:0::1/128", false},
		{"10.0.0.2/24, 10.0.0.3/24, fd00::2/64", true},
	} {
		got := ValidateAWGProfile(strings.Replace(fixtureAWGProfile(), "10.0.0.2/32", tc.addresses, 1))
		if got != tc.valid {
			t.Errorf("%s: admitted=%v, want %v", tc.addresses, got, tc.valid)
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
