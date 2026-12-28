//go:build !android

package embeddedcore

import (
	"context"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"net"
	"net/netip"
	"slices"
	"strconv"
	"strings"

	"github.com/amnezia-vpn/amneziawg-go/v3/conn"
	"github.com/amnezia-vpn/amneziawg-go/v3/device"
	"github.com/amnezia-vpn/amneziawg-go/v3/tun/netstack"
)

var errAWGProfile = errors.New("unsupported single-peer AWG profile")

type awgProfile struct {
	addresses, dns []netip.Addr
	mtu            int
	device, peer   []string
	endpoint       string
}

// Only protocol fields reach UAPI. In particular, wg-quick shell hooks,
// OS routes, extra peers and listen ports are never applied to the device.
var awgOptions = map[string]string{
	"jc": "jc", "jmin": "jmin", "jmax": "jmax", "s1": "s1", "s2": "s2", "s3": "s3", "s4": "s4",
	"h1": "h1", "h2": "h2", "h3": "h3", "h4": "h4", "i1": "i1", "i2": "i2", "i3": "i3", "i4": "i4", "i5": "i5",
	"headerprotectionkey": "header_protection_key", "contentpaddingaddition": "content_padding_addition",
	"rekeyaftertime": "rekey_after_time", "rekeytimeout": "rekey_timeout", "rejectaftertime": "reject_after_time",
	"keepalivetimeout": "keepalive_timeout", "maxhandshakeattempts": "max_handshake_attempts",
	"randomtrailers": "random_trailers", "disablecookies": "disable_cookies",
}

func awgKey(value string) (string, error) {
	raw, err := base64.StdEncoding.Strict().DecodeString(value)
	if err != nil || len(raw) != 32 || strings.Trim(string(raw), "\x00") == "" {
		return "", errAWGProfile
	}
	return hex.EncodeToString(raw), nil
}

func validAWGKeepalive(value string) bool {
	var r device.UintRange
	return r.FromString(value) == nil
}

// ValidateAWGProfile checks the single-peer import grammar without opening the tunnel.
func ValidateAWGProfile(text string) bool {
	_, err := parseAWG(text)
	return err == nil
}

func parseAWG(text string) (*awgProfile, error) {
	if len(text) == 0 || len(text) > 16384 {
		return nil, errAWGProfile
	}
	p := &awgProfile{mtu: 1280}
	section := ""
	seen := make(map[string]bool)
	var publicKey string
	options := make(map[string]string)
	var allowed []netip.Prefix
	addresses := make(map[netip.Addr]bool)
	for _, raw := range strings.Split(text, "\n") {
		line, _, _ := strings.Cut(raw, "#")
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		if strings.ContainsAny(line, "\x00\r") {
			return nil, errAWGProfile
		}
		if strings.HasPrefix(line, "[") {
			section = strings.ToLower(line)
			if (section != "[interface]" && section != "[peer]") || seen[section] {
				return nil, errAWGProfile
			}
			seen[section] = true
			continue
		}
		key, value, ok := strings.Cut(line, "=")
		key, value = strings.ToLower(strings.TrimSpace(key)), strings.TrimSpace(value)
		field := section + key
		if !ok || value == "" || seen[field] {
			return nil, errAWGProfile
		}
		seen[field] = true
		switch field {
		case "[interface]address":
			for _, item := range strings.Split(value, ",") {
				prefix, err := netip.ParsePrefix(strings.TrimSpace(item))
				ip := prefix.Addr().Unmap()
				if err != nil || ip.IsUnspecified() || ip.IsMulticast() || addresses[ip] {
					return nil, errAWGProfile
				}
				addresses[ip] = true
				p.addresses = append(p.addresses, ip)
			}
		case "[interface]dns":
			for _, item := range strings.Split(value, ",") {
				ip, err := netip.ParseAddr(strings.TrimSpace(item))
				ip = ip.Unmap()
				if err != nil || ip.Zone() != "" || ip.IsUnspecified() || ip.IsMulticast() {
					return nil, errAWGProfile
				}
				p.dns = append(p.dns, ip)
			}
		case "[interface]mtu":
			mtu, err := strconv.Atoi(value)
			if err != nil || mtu < 1280 || mtu > 9000 {
				return nil, errAWGProfile
			}
			p.mtu = mtu
		case "[interface]privatekey", "[peer]presharedkey", "[peer]publickey":
			key, err := awgKey(value)
			if err != nil {
				return nil, err
			}
			switch field {
			case "[interface]privatekey":
				p.device = append(p.device, "private_key="+key)
			case "[peer]publickey":
				publicKey = key
			default:
				p.peer = append(p.peer, "preshared_key="+key)
			}
		case "[peer]endpoint":
			host, port, err := net.SplitHostPort(value)
			n, pe := strconv.ParseUint(port, 10, 16)
			if err != nil || host == "" || pe != nil || n == 0 {
				return nil, errAWGProfile
			}
			p.endpoint = net.JoinHostPort(host, port)
		case "[peer]allowedips":
			for _, item := range strings.Split(value, ",") {
				prefix, err := netip.ParsePrefix(strings.TrimSpace(item))
				if err != nil {
					return nil, errAWGProfile
				}
				allowed = append(allowed, prefix)
				p.peer = append(p.peer, "allowed_ip="+prefix.String())
			}
		case "[peer]persistentkeepalive":
			if !validAWGKeepalive(value) {
				return nil, errAWGProfile
			}
			p.peer = append(p.peer, "persistent_keepalive_interval="+value)
		default:
			wire, ok := awgOptions[key]
			if section != "[interface]" || !ok {
				return nil, errAWGProfile
			}
			if wire == "header_protection_key" {
				var err error
				value, err = awgKey(value)
				if err != nil {
					return nil, err
				}
			}
			if wire == "keepalive_timeout" && !validAWGKeepalive(value) {
				return nil, errAWGProfile
			}
			p.device = append(p.device, wire+"="+value)
			options[wire] = value
		}
	}
	// Keep only resolvers reachable via an interface family and this peer's routes.
	p.dns = slices.DeleteFunc(p.dns, func(ip netip.Addr) bool {
		return !slices.ContainsFunc(p.addresses, func(local netip.Addr) bool { return local.Is4() == ip.Is4() }) ||
			!slices.ContainsFunc(allowed, func(route netip.Prefix) bool { return route.Contains(ip) })
	})
	if len(options) == 0 || len(p.dns) == 0 || !withinAWGBudget(options, p.mtu) || p.endpoint == "" || !seen["[interface]privatekey"] ||
		publicKey == "" || !seen["[peer]allowedips"] {
		return nil, errAWGProfile
	}
	p.peer = append([]string{"replace_peers=true", "public_key=" + publicKey}, p.peer...)
	return p, nil
}

type awgPeer struct {
	stack  *netstack.Net
	engine *device.Device
}

func startAWGPeer(ctx context.Context, config string) (*awgPeer, error) {
	p, err := parseAWG(config)
	if err != nil {
		return nil, err
	}
	host, port, _ := net.SplitHostPort(p.endpoint)
	if _, err := netip.ParseAddr(host); err != nil {
		// Only the configured relay itself is bootstrapped outside the tunnel.
		addresses, err := net.DefaultResolver.LookupNetIP(ctx, "ip", host)
		if err != nil || len(addresses) == 0 {
			return nil, errors.New("AWG peer unavailable")
		}
		host = addresses[0].Unmap().String()
	}
	tun, stack, err := netstack.CreateNetTUN(p.addresses, p.dns, p.mtu)
	if err != nil {
		return nil, errors.New("AWG network stack unavailable")
	}
	engine := device.NewDevice(tun, conn.NewDefaultBind(), device.NewLogger(device.LogLevelSilent, ""))
	lines := append(p.device, p.peer...)
	lines = append(lines, "endpoint="+net.JoinHostPort(host, port))
	if err := engine.IpcSet(strings.Join(lines, "\n") + "\n"); err != nil {
		engine.Close()
		return nil, errAWGProfile
	}
	if err := engine.Up(); err != nil {
		engine.Close()
		return nil, errors.New("AWG network unavailable")
	}
	return &awgPeer{stack: stack, engine: engine}, nil
}

func (a *awgPeer) dial(ctx context.Context, network, address string) (net.Conn, error) {
	return a.stack.DialContext(ctx, network, address)
}

func (a *awgPeer) close() { a.engine.Close() }
