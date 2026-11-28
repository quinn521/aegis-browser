package main

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"io"
	"math"
	"net"
	"net/http"
	"net/netip"
	"strconv"
	"strings"
)

type loopbackProtocol int

const maxLoopbackHeader = 8192

type loopbackTarget struct {
	host string
	port uint16
}

func (p loopbackProtocol) validPort(port uint16) bool {
	return p == loopbackHTTP || (p == loopbackSOCKS5 && (port == 0 || port == fixedSOCKS5Port))
}

func (p loopbackProtocol) negotiate(input *bufio.Reader, output io.Writer) (loopbackTarget, bool) {
	if p == loopbackSOCKS5 {
		return readSOCKS5Connect(input, output)
	}
	return readHTTPConnect(input, output)
}

func (p loopbackProtocol) reply(output io.Writer, connected bool) error {
	if p == loopbackSOCKS5 {
		code := byte(0x01)
		if connected {
			code = 0x00
		}
		return writeSOCKS5Status(output, code)
	}
	if connected {
		_, err := io.WriteString(output, "HTTP/1.1 200 Connection Established\r\n\r\n")
		return err
	}
	_, err := io.WriteString(output, "HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
	return err
}

func readHTTPConnect(input *bufio.Reader, output io.Writer) (loopbackTarget, bool) {
	// Consume at most one header block. Keep any coalesced tunnel bytes in
	// the original buffered reader for the relay.
	var header bytes.Buffer
	for {
		line, err := input.ReadSlice('\n')
		if err != nil || header.Len()+len(line) > maxLoopbackHeader || !bytes.HasSuffix(line, []byte("\r\n")) {
			return loopbackTarget{}, false
		}
		header.Write(line)
		if len(line) == 2 {
			break
		}
	}
	request, err := http.ReadRequest(bufio.NewReader(&header))
	if err != nil {
		return loopbackTarget{}, false
	}
	if request.Method != http.MethodConnect {
		io.WriteString(output, "HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
		return loopbackTarget{}, false
	}
	if request.ProtoMajor != 1 || request.ProtoMinor > 1 || len(request.TransferEncoding) != 0 || request.ContentLength != 0 {
		return loopbackTarget{}, false
	}
	host, rawPort, err := net.SplitHostPort(request.RequestURI)
	if err != nil {
		return loopbackTarget{}, false
	}
	port, err := strconv.ParseUint(rawPort, 10, 16)
	if err != nil {
		return loopbackTarget{}, false
	}
	return connectTarget(host, uint16(port))
}

func readSOCKS5Connect(input *bufio.Reader, output io.Writer) (loopbackTarget, bool) {
	var greeting [2]byte
	if _, err := io.ReadFull(input, greeting[:]); err != nil || greeting[0] != 0x05 || greeting[1] == 0 {
		return loopbackTarget{}, false
	}
	var methods [math.MaxUint8]byte
	if _, err := io.ReadFull(input, methods[:greeting[1]]); err != nil {
		return loopbackTarget{}, false
	}
	if !bytes.Contains(methods[:greeting[1]], []byte{0x00}) {
		output.Write([]byte{0x05, 0xff})
		return loopbackTarget{}, false
	}
	if _, err := output.Write([]byte{0x05, 0x00}); err != nil {
		return loopbackTarget{}, false
	}

	var request [4]byte
	if _, err := io.ReadFull(input, request[:]); err != nil || request[0] != 0x05 || request[2] != 0x00 {
		return loopbackTarget{}, false
	}
	if request[1] != 0x01 {
		writeSOCKS5Status(output, 0x07)
		return loopbackTarget{}, false
	}
	host, code := readSOCKS5Host(input, request[3])
	if code != 0 {
		writeSOCKS5Status(output, code)
		return loopbackTarget{}, false
	}
	var port [2]byte
	if _, err := io.ReadFull(input, port[:]); err != nil {
		return loopbackTarget{}, false
	}
	target, ok := connectTarget(host, binary.BigEndian.Uint16(port[:]))
	if !ok {
		writeSOCKS5Status(output, 0x01)
	}
	return target, ok
}

func readSOCKS5Host(input *bufio.Reader, addressType byte) (string, byte) {
	switch addressType {
	case 0x01, 0x04:
		var address [16]byte
		length := 16
		if addressType == 0x01 {
			length = 4
		}
		if _, err := io.ReadFull(input, address[:length]); err != nil {
			return "", 0x01
		}
		host, _ := netip.AddrFromSlice(address[:length])
		return host.String(), 0
	case 0x03:
		length, err := input.ReadByte()
		if err != nil || length == 0 {
			return "", 0x01
		}
		var domain [math.MaxUint8]byte
		if _, err := io.ReadFull(input, domain[:length]); err != nil {
			return "", 0x01
		}
		return string(domain[:length]), 0
	default:
		return "", 0x08
	}
}

func writeSOCKS5Status(output io.Writer, code byte) error {
	_, err := output.Write([]byte{0x05, code, 0x00, 0x01, 0, 0, 0, 0, 0, 0})
	return err
}

func connectTarget(host string, port uint16) (loopbackTarget, bool) {
	if port == 0 || host == "" || len(host) > 253 {
		return loopbackTarget{}, false
	}
	if address, err := netip.ParseAddr(host); err == nil {
		if address.Zone() != "" {
			return loopbackTarget{}, false
		}
		return loopbackTarget{host: address.String(), port: port}, true
	}
	for label := range strings.SplitSeq(strings.TrimSuffix(host, "."), ".") {
		if len(label) == 0 || len(label) > 63 || label[0] == '-' || label[len(label)-1] == '-' {
			return loopbackTarget{}, false
		}
		for _, c := range label {
			if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '-') {
				return loopbackTarget{}, false
			}
		}
	}
	return loopbackTarget{host: host, port: port}, true
}
