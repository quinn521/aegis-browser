package embeddedcore

import (
	"context"
	"encoding/json"
	"errors"
	"net"
	"strconv"

	xnet "github.com/xtls/xray-core/common/net"
	"github.com/xtls/xray-core/core"
)

type wholeBackend interface {
	dial(context.Context, string, string) (net.Conn, error)
	close()
}

type wholeReality struct{ runtime *Runtime }

// The caller supplies the existing, validated Reality/Vision client document.
// Reconstruct the allowlisted outbound rather than copying arbitrary listeners,
// routing rules, log sinks or fallback outbounds from the supplied document.
func startWholeReality(text string) (*wholeReality, error) {
	invalid := errors.New("invalid whole-route REALITY profile")
	var config struct {
		Outbounds []struct {
			Protocol string
			Settings struct {
				VNext []struct {
					Address string
					Port    uint16
					Users   []struct{ ID, Encryption, Flow string }
				}
			}
			StreamSettings struct {
				Network, Security string
				RealitySettings   struct{ ServerName, PublicKey, ShortID, Fingerprint, SpiderX string }
			}
		}
	}
	if len(text) > 16384 || json.Unmarshal([]byte(text), &config) != nil || len(config.Outbounds) != 1 {
		return nil, invalid
	}
	out := config.Outbounds[0]
	if out.Protocol != "vless" || len(out.Settings.VNext) != 1 || out.StreamSettings.Security != "reality" ||
		(out.StreamSettings.Network != "tcp" && out.StreamSettings.Network != "raw") {
		return nil, invalid
	}
	peer := out.Settings.VNext[0]
	if peer.Address == "" || peer.Port == 0 || len(peer.Users) != 1 {
		return nil, invalid
	}
	user, settings := peer.Users[0], out.StreamSettings.RealitySettings
	if user.ID == "" || user.Encryption != "none" || user.Flow != "xtls-rprx-vision" || settings.PublicKey == "" || settings.ServerName == "" {
		return nil, invalid
	}
	client := map[string]any{
		"log": map[string]any{"loglevel": "none", "access": "none", "error": "none"},
		"outbounds": []any{map[string]any{
			"protocol": "vless", "settings": map[string]any{"vnext": []any{map[string]any{
				"address": peer.Address, "port": peer.Port, "users": []any{map[string]any{
					"id": user.ID, "encryption": "none", "flow": "xtls-rprx-vision-udp443",
				}},
			}}},
			"streamSettings": map[string]any{"network": "tcp", "security": "reality", "realitySettings": map[string]any{
				"serverName": settings.ServerName, "publicKey": settings.PublicKey, "shortId": settings.ShortID,
				"fingerprint": settings.Fingerprint, "spiderX": settings.SpiderX,
			}},
		}},
	}
	data, err := json.Marshal(client)
	if err != nil {
		return nil, invalid
	}
	r := NewRuntime()
	if err := r.Start(string(data)); err != nil {
		return nil, invalid
	}
	return &wholeReality{runtime: r}, nil
}

func (r *wholeReality) dial(ctx context.Context, network, address string) (net.Conn, error) {
	host, port, err := net.SplitHostPort(address)
	n, errPort := strconv.ParseUint(port, 10, 16)
	if err != nil || host == "" || errPort != nil || n == 0 {
		return nil, errors.New("invalid relay target")
	}
	var dest xnet.Destination
	switch network {
	case "udp":
		dest = xnet.UDPDestination(xnet.ParseAddress(host), xnet.Port(n))
	case "tcp":
		dest = xnet.TCPDestination(xnet.ParseAddress(host), xnet.Port(n))
	default:
		return nil, errors.New("unsupported target transport")
	}
	r.runtime.mu.Lock()
	inst := r.runtime.instance
	r.runtime.mu.Unlock()
	if inst == nil {
		return nil, errNotRunning
	}
	return core.Dial(ctx, inst, dest)
}

func (r *wholeReality) close() { _ = r.runtime.Stop() }
