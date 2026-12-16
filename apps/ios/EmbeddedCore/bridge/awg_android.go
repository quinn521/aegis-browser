//go:build android

package embeddedcore

import (
	"context"
	"errors"
	"net"
)

var errAWGUnsupported = errors.New("AWG unsupported on Android")

type awgPeer struct {
	_ byte
}

func startAWGPeer(ctx context.Context, config string) (*awgPeer, error) {
	return nil, errAWGUnsupported
}

func (a *awgPeer) dial(ctx context.Context, network, address string) (net.Conn, error) {
	return nil, errAWGUnsupported
}

func (a *awgPeer) close() {}
