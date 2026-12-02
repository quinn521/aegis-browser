package embeddedcore

import (
	"bytes"
	"context"
	"crypto/ecdh"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"testing"
	"time"

	quic "github.com/apernet/quic-go"
	"github.com/apernet/quic-go/http3"
	"github.com/xtls/xray-core/core"
)

func wholeTestKey(t *testing.T) *ecdh.PrivateKey {
	t.Helper()
	k, err := ecdh.X25519().GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	return k
}

func wholeTestEcho(t *testing.T, tcp net.Listener, udp net.PacketConn) {
	t.Helper()
	t.Cleanup(func() { tcp.Close(); udp.Close() })
	go func() {
		for {
			c, err := tcp.Accept()
			if err != nil {
				return
			}
			go func() { defer c.Close(); _, _ = io.Copy(c, c) }()
		}
	}()
	go func() {
		buf := make([]byte, 65535)
		for {
			n, addr, err := udp.ReadFrom(buf)
			if err != nil {
				return
			}
			_, _ = udp.WriteTo(buf[:n], addr)
		}
	}()
}

type fixtureService func(*testing.T, net.Listener, net.PacketConn)

func wholeTestReality(t *testing.T, serve fixtureService) (string, string, string) {
	t.Helper()
	cover := httptest.NewUnstartedServer(http.NotFoundHandler())
	cover.TLS = &tls.Config{MinVersion: tls.VersionTLS13, CurvePreferences: []tls.CurveID{tls.X25519}}
	cover.EnableHTTP2 = true
	cover.StartTLS()
	t.Cleanup(cover.Close)
	tcp, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	udp, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	serve(t, tcp, udp)
	portReservation, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := portReservation.Addr().(*net.TCPAddr).Port
	portReservation.Close()
	key := wholeTestKey(t)
	raw := base64.RawURLEncoding.EncodeToString
	id := "f15523c4-76dd-4a11-8f22-d69e561469ee"
	// Only the controlled server maps UDP/443 onto an ephemeral echo port.
	server := fmt.Sprintf(`{
        "log": {"loglevel":"none"},
        "inbounds": [{"listen":"127.0.0.1","port":%d,"protocol":"vless",
            "settings":{"clients":[{"id":%q,"flow":"xtls-rprx-vision"}],"decryption":"none"},
            "streamSettings":{"network":"tcp","security":"reality","realitySettings":{
                "target":%q,"serverNames":["example.com"],"privateKey":%q,"shortIds":["0123456789abcdef"]}}}],
        "outbounds":[{"tag":"tcp","protocol":"freedom","settings":{
            "finalRules":[{"action":"allow","ip":["127.0.0.1/32"],"network":"tcp","port":%d}]}},
            {"tag":"udp","protocol":"freedom","settings":{"redirect":%q,
            "finalRules":[{"action":"allow","ip":["127.0.0.1/32"],"network":"udp","port":"443,%d"}]}}],
        "routing":{"rules":[{"type":"field","network":"udp","outboundTag":"udp"}]}}`,
		port, id, cover.Listener.Addr().String(), raw(key.Bytes()), tcp.Addr().(*net.TCPAddr).Port,
		udp.LocalAddr().String(), udp.LocalAddr().(*net.UDPAddr).Port)
	instance, err := core.StartInstance("json", []byte(server))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { instance.Close() })
	client := fmt.Sprintf(`{"outbounds":[{"protocol":"vless","settings":{"vnext":[{"address":"127.0.0.1",
        "port":%d,"users":[{"id":%q,"encryption":"none","flow":"xtls-rprx-vision"}]}]},
        "streamSettings":{"network":"tcp","security":"reality","realitySettings":{"serverName":"example.com",
        "publicKey":%q,"shortId":"0123456789abcdef","fingerprint":"chrome","spiderX":"/"}}}]}`,
		port, id, raw(key.PublicKey().Bytes()))
	return client, tcp.Addr().String(), "127.0.0.1:443"
}

type fixtureOrigin struct{ tcp, udp string }

func (f fixtureOrigin) dial(ctx context.Context, network, address string) (net.Conn, error) {
	var target string
	switch {
	case network == "tcp" && address == "website.test:8443":
		target = f.tcp
	case network == "udp" && address == "website.test:443":
		target = f.udp
	default:
		return nil, fmt.Errorf("unexpected fixture destination")
	}
	return (&net.Dialer{}).DialContext(ctx, network, target)
}
func (fixtureOrigin) close() {}
func TestWholeRouteTCPAndUDP443(t *testing.T) {
	const tcp, udp = "website.test:8443", "website.test:443"
	var remote *fixtureRelay
	profile, _, gateway := wholeTestReality(t, func(t *testing.T, unused net.Listener, packets net.PacketConn) {
		unused.Close()
		peerTCP, err := net.Listen("tcp4", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		peerUDP, err := net.ListenPacket("udp4", "127.0.0.1:0")
		if err != nil {
			peerTCP.Close()
			t.Fatal(err)
		}
		wholeTestEcho(t, peerTCP, peerUDP)
		remote, err = newFixtureRelay(fixtureOrigin{tcp: peerTCP.Addr().String(), udp: peerUDP.LocalAddr().String()}, packets)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(remote.Close)
	})
	route, err := NewWholeRoute(profile, gateway)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(route.Close)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	leaf, err := x509.ParseCertificate(remote.Certificate())
	if err != nil {
		t.Fatal(err)
	}
	pool := x509.NewCertPool()
	pool.AddCert(leaf)
	addr := net.JoinHostPort("127.0.0.1", strconv.Itoa(route.Port()))
	q, err := quic.DialAddr(ctx, addr, &tls.Config{ServerName: "127.0.0.1", RootCAs: pool, NextProtos: []string{"h3"}, MinVersion: tls.VersionTLS13}, &quic.Config{EnableDatagrams: true, HandshakeIdleTimeout: 12 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	defer q.CloseWithError(0, "")
	h3 := (&http3.Transport{EnableDatagrams: true}).NewClientConn(q)
	header := http.Header{"Proxy-Authorization": []string{remote.Authorization()}}
	open := func(req *http.Request, expected int) *http3.RequestStream {
		t.Helper()
		s, err := h3.OpenRequestStream(ctx)
		if err != nil {
			t.Fatal(err)
		}
		deadline, _ := ctx.Deadline()
		s.SetDeadline(deadline)
		if err = s.SendRequestHeader(req); err != nil {
			t.Fatal(err)
		}
		resp, err := s.ReadResponse()
		if err != nil {
			t.Fatal(err)
		}
		if resp.StatusCode != expected {
			t.Fatalf("relay response %d, expected %d", resp.StatusCode, expected)
		}
		return s
	}
	denied := open(&http.Request{Method: "CONNECT", URL: &url.URL{Host: tcp}, Host: tcp}, http.StatusProxyAuthRequired)
	denied.CancelRead(0)
	denied.Close()
	stream := open(&http.Request{Method: "CONNECT", URL: &url.URL{Host: tcp}, Host: tcp, Header: header}, http.StatusOK)
	payload := make([]byte, 512)
	if _, err = rand.Read(payload); err != nil {
		t.Fatal(err)
	}
	if _, err = stream.Write(payload); err != nil {
		t.Fatal(err)
	}
	reply := make([]byte, len(payload))
	if _, err = io.ReadFull(stream, reply); err != nil || !bytes.Equal(reply, payload) {
		t.Fatalf("TCP echo failed: %v", err)
	}
	stream.CancelRead(0)
	stream.Close()
	host, port, _ := net.SplitHostPort(udp)
	probe := open(&http.Request{Method: "CONNECT", Proto: "connect-udp", URL: &url.URL{Scheme: "https", Host: addr, Path: "/.well-known/masque/udp/" + host + "/" + port + "/"}, Header: header}, http.StatusOK)
	for _, size := range []int{13, 1200} {
		data := make([]byte, size+1)
		if _, err = rand.Read(data[1:]); err != nil {
			t.Fatal(err)
		}
		if err = probe.SendDatagram(data); err != nil {
			t.Fatal(err)
		}
		got, err := probe.ReceiveDatagram(ctx)
		if err != nil || !bytes.Equal(got, data) {
			t.Fatalf("UDP/443 echo %d bytes: %v", size, err)
		}
	}
	remote.Revoke()
	refused := open(&http.Request{Method: "CONNECT", URL: &url.URL{Host: tcp}, Host: tcp, Header: header}, http.StatusProxyAuthRequired)
	refused.CancelRead(0)
	refused.Close()
	probe.Close()
}

func TestWholeRouteRejectsUnsupportedInput(t *testing.T) {
	fake := hex.EncodeToString(make([]byte, 32))
	data, _ := json.Marshal(map[string]string{"private": fake})
	if _, err := startWholeReality(string(data)); err == nil {
		t.Fatal("untyped REALITY accepted")
	}
}

// The gateway address is fixed. Two independent QUIC clients must not share replies,
// and after revocation the address stays reserved until WebKit retires its stores.
func TestWholeRouteGatewayForwarder(t *testing.T) {
	profile, _, gateway := wholeTestReality(t, wholeTestEcho)
	route, err := NewWholeRoute(profile, gateway)
	if err != nil {
		t.Fatal(err)
	}
	defer route.Close()
	address := &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: route.Port()}
	for range 2 {
		c, err := net.DialUDP("udp4", nil, address)
		if err != nil {
			t.Fatal(err)
		}
		defer c.Close()
		c.SetDeadline(time.Now().Add(8 * time.Second))
		payload := make([]byte, 1250)
		if _, err = rand.Read(payload); err != nil {
			t.Fatal(err)
		}
		if _, err = c.Write(payload); err != nil {
			t.Fatal(err)
		}
		reply := make([]byte, len(payload)+32)
		n, err := c.Read(reply)
		if err != nil || !bytes.Equal(reply[:n], payload) {
			t.Fatalf("gateway datagram: %v", err)
		}
	}
	route.Revoke()
	if route.IsRunning() {
		t.Fatal("revoked route still ready")
	}
	if duplicate, err := net.ListenUDP("udp4", address); err == nil {
		duplicate.Close()
		t.Fatal("port released before document retirement")
	}
}
