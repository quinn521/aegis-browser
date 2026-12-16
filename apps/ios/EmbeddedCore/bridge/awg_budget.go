//go:build !android

package embeddedcore

import (
	"encoding/hex"
	"strconv"
	"strings"

	"github.com/amnezia-vpn/amneziawg-go/v3/device"
)

// Use the pinned iOS engine's buffer size on every host, including offline tests.
const (
	awgPacketBytes    = 1700
	awgHandshakeBytes = 64 * 1024
	awgMaxJunkPackets = 64
)

// Check all allocation-driving fields before starting the device. Reserve one
// full datagram for the padded handshake including its optional random trailer.
func withinAWGBudget(options map[string]string, mtu int) bool {
	var sizes = map[string]int{}
	for _, field := range []string{"jc", "jmin", "jmax", "s1", "s2", "s3", "s4"} {
		if raw, ok := options[field]; ok {
			n, err := strconv.ParseUint(raw, 10, 16)
			if err != nil || n > awgPacketBytes {
				return false
			}
			sizes[field] = int(n)
		}
	}
	if sizes["jc"] > awgMaxJunkPackets || sizes["jmin"] > sizes["jmax"] ||
		sizes["s1"]+device.MessageInitiationSize > awgPacketBytes ||
		sizes["s2"]+device.MessageResponseSize > awgPacketBytes ||
		sizes["s3"]+device.MessageCookieReplySize > awgPacketBytes ||
		sizes["s4"]+mtu+device.MinMessageSize > awgPacketBytes {
		return false
	}
	total := awgPacketBytes + sizes["jc"]*sizes["jmax"]
	for _, field := range []string{"i1", "i2", "i3", "i4", "i5"} {
		if spec, ok := options[field]; ok {
			n, ok := awgTemplateBytes(spec)
			if !ok {
				return false
			}
			total += n
		}
	}
	return total <= awgHandshakeBytes
}

// The pinned device expands each I template with an empty source packet.
// Measure tags without constructing or expanding the native obfuscation chain.
func awgTemplateBytes(spec string) (int, bool) {
	total := 0
	for {
		_, after, found := strings.Cut(spec, "<")
		if !found {
			return total, true
		}
		tag, rest, closed := strings.Cut(after, ">")
		fields := strings.Fields(tag)
		if !closed || len(fields) == 0 {
			return 0, false
		}
		arg := ""
		if len(fields) > 1 {
			arg = fields[1]
		}
		switch fields[0] {
		case "r", "rc", "rd", "dz":
			n, err := strconv.ParseUint(arg, 10, 16)
			if err != nil {
				return 0, false
			}
			total += int(n)
		case "b":
			raw := strings.TrimPrefix(arg, "0x")
			if len(raw) == 0 || len(raw) > 2*awgPacketBytes {
				return 0, false
			}
			literal, err := hex.DecodeString(raw)
			if err != nil {
				return 0, false
			}
			total += len(literal)
		case "t":
			total += 4
		case "d", "ds":
			// The empty source contributes no bytes.
		default:
			return 0, false
		}
		if total > awgPacketBytes {
			return 0, false
		}
		spec = rest
	}
}
