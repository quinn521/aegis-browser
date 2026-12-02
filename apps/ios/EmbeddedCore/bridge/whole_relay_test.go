package embeddedcore

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/subtle"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"errors"
	"io"
	"math/big"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	quic "github.com/apernet/quic-go"
	"github.com/apernet/quic-go/http3"
	"github.com/apernet/quic-go/quicvarint"
)

// Private, authenticated MASQUE server used only by the paired-node fixtures.
type fixtureRelay struct {
	backend     wholeBackend
	socket      net.PacketConn
	listener    *quic.EarlyListener
	server      *http3.Server
	cancel      context.CancelFunc
	ctx         context.Context
	certificate []byte
	token       string
	closing     sync.Once
	stopped     chan struct{}
	accepting   atomic.Bool
	slots       chan struct{}
}

func relayCertificate() (tls.Certificate, error) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return tls.Certificate{}, err
	}
	serial, err := rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 127))
	if err != nil {
		return tls.Certificate{}, err
	}
	now := time.Now()
	leaf := &x509.Certificate{SerialNumber: serial, NotBefore: now.Add(-time.Minute), NotAfter: now.Add(48 * time.Hour),
		IPAddresses: []net.IP{net.IPv4(127, 0, 0, 1)}, KeyUsage: x509.KeyUsageDigitalSignature,
		ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}}
	der, err := x509.CreateCertificate(rand.Reader, leaf, leaf, &key.PublicKey, key)
	return tls.Certificate{Certificate: [][]byte{der}, PrivateKey: key}, err
}

func newFixtureRelay(backend wholeBackend, socket net.PacketConn) (*fixtureRelay, error) {
	cert, err := relayCertificate()
	if err != nil {
		return nil, err
	}
	secret := make([]byte, 32)
	if _, err := rand.Read(secret); err != nil {
		return nil, err
	}
	cfg := http3.ConfigureTLSConfig(&tls.Config{Certificates: []tls.Certificate{cert}, MinVersion: tls.VersionTLS13})
	listener, err := quic.ListenEarly(socket, cfg, &quic.Config{EnableDatagrams: true, Allow0RTT: false})
	if err != nil {
		socket.Close()
		return nil, err
	}
	ctx, cancel := context.WithCancel(context.Background())
	r := &fixtureRelay{backend: backend, socket: socket, listener: listener, certificate: cert.Certificate[0],
		token: base64.RawURLEncoding.EncodeToString(secret), stopped: make(chan struct{}), ctx: ctx, cancel: cancel, slots: make(chan struct{}, 128)}
	r.server = &http3.Server{EnableDatagrams: true, MaxHeaderBytes: 8192, Handler: http.HandlerFunc(r.serve)}
	r.accepting.Store(true)
	go func() { _ = r.server.ServeListener(listener); r.accepting.Store(false); close(r.stopped) }()
	return r, nil
}

func (r *fixtureRelay) Certificate() []byte   { return append([]byte(nil), r.certificate...) }
func (r *fixtureRelay) Authorization() string { return "Bearer " + r.token }
func (r *fixtureRelay) IsRunning() bool       { return r.accepting.Load() }

// Revoke closes admission and cancels every active flow before consumers switch routes.
func (r *fixtureRelay) Revoke() {
	r.accepting.Store(false)
	r.cancel()
}

func (r *fixtureRelay) Close() {
	r.Revoke()
	r.closing.Do(func() {
		_ = r.server.Close()
		_ = r.listener.Close()
		_ = r.socket.Close()
		<-r.stopped
		r.backend.close()
	})
}

func udpTarget(u *url.URL) (string, bool) {
	const prefix = "/.well-known/masque/udp/"
	path := u.EscapedPath()
	if u.RawQuery != "" || !strings.HasPrefix(path, prefix) || !strings.HasSuffix(path, "/") {
		return "", false
	}
	parts := strings.Split(strings.TrimSuffix(strings.TrimPrefix(path, prefix), "/"), "/")
	if len(parts) != 2 {
		return "", false
	}
	host, err := url.PathUnescape(parts[0])
	if err != nil || host == "" || strings.ContainsAny(host, "/%?#@ \t\r\n\x00") {
		return "", false
	}
	host = strings.TrimSuffix(strings.TrimPrefix(host, "["), "]")
	port, err := strconv.ParseUint(parts[1], 10, 16)
	if err != nil || port == 0 {
		return "", false
	}
	return net.JoinHostPort(host, strconv.Itoa(int(port))), true
}

func (r *fixtureRelay) serve(w http.ResponseWriter, req *http.Request) {
	if !r.IsRunning() || subtle.ConstantTimeCompare([]byte(req.Header.Get("Proxy-Authorization")), []byte(r.Authorization())) != 1 {
		w.WriteHeader(http.StatusProxyAuthRequired)
		return
	}
	if req.Method != "CONNECT" {
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}
	select {
	case r.slots <- struct{}{}:
		defer func() { <-r.slots }()
	default:
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}
	network, target := "tcp", req.Host
	switch req.Proto {
	case "connect-udp":
		var ok bool
		target, ok = udpTarget(req.URL)
		if !ok {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		network = "udp"
	case "HTTP/3.0":
		host, port, err := net.SplitHostPort(target)
		n, pe := strconv.ParseUint(port, 10, 16)
		if err != nil || host == "" || pe != nil || n == 0 {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
	default:
		w.WriteHeader(http.StatusNotImplemented)
		return
	}
	ctx, cancel := context.WithCancel(req.Context())
	defer cancel()
	stop := context.AfterFunc(r.ctx, cancel)
	defer stop()
	timeout := time.AfterFunc(15*time.Second, cancel)
	conn, err := r.backend.dial(ctx, network, target)
	timeout.Stop()
	if err != nil {
		w.WriteHeader(http.StatusBadGateway)
		return
	}
	defer conn.Close()
	closeOnCancel := context.AfterFunc(ctx, func() { _ = conn.Close() })
	defer closeOnCancel()
	if network == "udp" {
		w.Header().Set("Capsule-Protocol", "?1")
	}
	w.WriteHeader(http.StatusOK)
	stream := w.(http3.HTTPStreamer).HTTPStream()
	defer stream.Close()
	if network == "tcp" {
		r.copyTCP(stream, conn)
	} else {
		r.copyUDP(ctx, stream, conn)
	}
}

func (r *fixtureRelay) copyTCP(s *http3.Stream, c net.Conn) {
	done := make(chan struct{})
	go func() {
		defer close(done)
		_, _ = io.Copy(c, s)
		if half, ok := c.(interface{ CloseWrite() error }); ok {
			_ = half.CloseWrite()
		}
	}()
	_, _ = io.Copy(s, c)
	s.CancelRead(0)
	_ = c.Close()
	<-done
}

func (r *fixtureRelay) copyUDP(parent context.Context, s *http3.Stream, c net.Conn) {
	ctx, cancel := context.WithCancel(parent)
	var workers sync.WaitGroup
	workers.Add(2)
	// A closed CONNECT stream also ends datagram forwarding when neither peer
	// has another packet to send. Unknown capsules are skipped.
	go func() { defer workers.Done(); _, _ = io.Copy(io.Discard, s); cancel() }()
	go func() {
		defer workers.Done()
		defer cancel()
		buffer := make([]byte, 65536)
		for {
			n, err := c.Read(buffer[1:])
			if err != nil {
				return
			}
			if err = s.SendDatagram(buffer[:n+1]); err != nil {
				var tooLarge *quic.DatagramTooLargeError
				if errors.As(err, &tooLarge) {
					continue
				}
				return
			}
		}
	}()
	for {
		payload, err := s.ReceiveDatagram(ctx)
		if err != nil {
			break
		}
		id, n, err := quicvarint.Parse(payload)
		if err != nil || id != 0 {
			continue
		}
		if _, err = c.Write(payload[n:]); err != nil {
			break
		}
	}
	cancel()
	s.CancelRead(0)
	_ = c.Close()
	workers.Wait()
}
