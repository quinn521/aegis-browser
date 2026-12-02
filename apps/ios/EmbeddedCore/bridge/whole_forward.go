package embeddedcore

import (
	"context"
	"crypto/tls"
	"errors"
	"net"
	"net/netip"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	quic "github.com/apernet/quic-go"
	xbuf "github.com/xtls/xray-core/common/buf"
)

// WholeRoute forwards encrypted QUIC datagrams to one operator-provisioned
// MASQUE gateway through one immutable egress. Only WebKit and the gateway
// participate in TLS. The app never holds the gateway's certificate key.
type WholeRoute struct {
	backend wholeBackend
	gateway string
	socket  *net.UDPConn
	ctx     context.Context
	cancel  context.CancelFunc
	running atomic.Bool
	revoke  sync.Once
	close   sync.Once
	mu      sync.Mutex
	flows   map[netip.AddrPort]*wholeFlow
	workers sync.WaitGroup
}

type wholeFlow struct {
	send     chan []byte
	lastUsed atomic.Int64
	cancel   context.CancelFunc
}

func NewWholeRoute(profile, gateway string) (*WholeRoute, error) {
	target, err := netip.ParseAddrPort(gateway)
	if err != nil || target.Port() == 0 || target.Addr().Zone() != "" || target.Addr().IsUnspecified() || target.Addr().IsMulticast() {
		return nil, errors.New("invalid MASQUE gateway")
	}
	backend, err := startWholeReality(profile)
	if err != nil {
		return nil, err
	}
	socket, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		backend.close()
		return nil, err
	}
	lifetime, stop := context.WithCancel(context.Background())
	r := &WholeRoute{backend: backend, gateway: target.String(), socket: socket, ctx: lifetime, cancel: stop, flows: make(map[netip.AddrPort]*wholeFlow)}
	r.running.Store(true)
	r.workers.Add(1)
	go r.receive()
	return r, nil
}

func (r *WholeRoute) Port() int       { return r.socket.LocalAddr().(*net.UDPAddr).Port }
func (r *WholeRoute) IsRunning() bool { return r.running.Load() }

// CheckGateway verifies the operator TLS identity across this selected tunnel,
// independent of DNS resolution for the WebKit-facing loopback alias.
func (r *WholeRoute) CheckGateway(host string) bool {
	ctx, cancel := context.WithTimeout(r.ctx, 9*time.Second)
	defer cancel()
	address := net.JoinHostPort("127.0.0.1", strconv.Itoa(r.Port()))
	c, err := quic.DialAddr(ctx, address, &tls.Config{ServerName: host, MinVersion: tls.VersionTLS13, NextProtos: []string{"h3"}}, &quic.Config{EnableDatagrams: true, HandshakeIdleTimeout: 8 * time.Second})
	if err != nil {
		return false
	}
	defer c.CloseWithError(0, "")
	return c.ConnectionState().SupportsDatagrams.Remote && r.IsRunning()
}

// Keep the local port reserved until all WebKit documents relinquish this route.
func (r *WholeRoute) Revoke() {
	r.revoke.Do(func() {
		r.running.Store(false)
		r.cancel()
		_ = r.socket.SetReadDeadline(time.Now())
	})
}

func (r *WholeRoute) Close() {
	r.close.Do(func() {
		r.Revoke()
		r.workers.Wait()
		_ = r.socket.Close()
		r.backend.close()
	})
}

func (r *WholeRoute) receive() {
	defer r.workers.Done()
	defer r.Revoke()
	var packet [65535]byte
	for {
		n, peer, err := r.socket.ReadFromUDPAddrPort(packet[:])
		if err != nil {
			return
		}
		if !r.running.Load() || !peer.Addr().IsLoopback() || n == 0 {
			continue
		}
		// QUIC packets larger than Xray's individual datagram buffer would be
		// fragmented by core.Dial. Let QUIC's path MTU discovery retry smaller.
		if n > xbuf.Size {
			continue
		}
		r.mu.Lock()
		f := r.flows[peer]
		if f == nil && len(r.flows) < 64 {
			ctx, cancel := context.WithCancel(r.ctx)
			f = &wholeFlow{send: make(chan []byte, 32), cancel: cancel}
			f.lastUsed.Store(time.Now().UnixNano())
			r.flows[peer] = f
			r.workers.Add(1)
			go r.runFlow(ctx, peer, f)
		}
		r.mu.Unlock()
		if f != nil {
			f.lastUsed.Store(time.Now().UnixNano())
			select {
			case f.send <- append([]byte(nil), packet[:n]...):
			default:
			}
		}
	}
}

func (r *WholeRoute) runFlow(ctx context.Context, peer netip.AddrPort, f *wholeFlow) {
	defer r.workers.Done()
	defer func() { f.cancel(); r.mu.Lock(); delete(r.flows, peer); r.mu.Unlock() }()
	c, err := r.backend.dial(ctx, "udp", r.gateway)
	if err != nil {
		return
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		defer f.cancel()
		var buf [65535]byte
		for {
			n, err := c.Read(buf[:])
			if err != nil || ctx.Err() != nil {
				return
			}
			if _, err = r.socket.WriteToUDPAddrPort(buf[:n], peer); err != nil {
				return
			}
			f.lastUsed.Store(time.Now().UnixNano())
		}
	}()
	stopRead := context.AfterFunc(ctx, func() { _ = c.Close() })
	defer func() { f.cancel(); _ = c.Close(); stopRead(); <-done }()
	tick := time.NewTicker(time.Minute)
	defer tick.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case b := <-f.send:
			if _, err = c.Write(b); err != nil {
				return
			}
		case now := <-tick.C:
			if now.Sub(time.Unix(0, f.lastUsed.Load())) >= 2*time.Minute {
				return
			}
		}
	}
}

// CheckWholeRelayHost requires the WebKit-facing DNS alias to resolve only to
// the address held by the forwarder. The gateway address is resolved separately.
func CheckWholeRelayHost(host string) bool {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	addresses, err := net.DefaultResolver.LookupNetIP(ctx, "ip", host)
	if err != nil || len(addresses) == 0 {
		return false
	}
	loopback := netip.AddrFrom4([4]byte{127, 0, 0, 1})
	for _, ip := range addresses {
		if ip.Unmap() != loopback {
			return false
		}
	}
	return true
}
