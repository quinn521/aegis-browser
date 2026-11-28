package embeddedcore

import (
	"context"
	"errors"
	"io"

	"github.com/xtls/xray-core/common"
	"github.com/xtls/xray-core/common/net"
	"github.com/xtls/xray-core/common/net/cnc"
	"github.com/xtls/xray-core/core"
	"github.com/xtls/xray-core/features/routing"
)

var errHalfClose = errors.New("stream does not support closing the write direction")

type halfCloseDialConfig struct {
	request     context.Context
	destination net.Destination
}

// Use the instance values supplied by Xray's object factory and preserve
// the request's deadline and cancellation.
type dispatchContext struct {
	context.Context
	instanceValues context.Context
}

func (c dispatchContext) Value(key any) any {
	if value := c.Context.Value(key); value != nil {
		return value
	}
	return c.instanceValues.Value(key)
}

type halfCloseConnection struct {
	net.Conn
	uplink io.Closer
}

func (c *halfCloseConnection) CloseWrite() error {
	return c.uplink.Close()
}

func init() {
	common.Must(common.RegisterConfig((*halfCloseDialConfig)(nil), func(instanceContext context.Context, input any) (any, error) {
		config := input.(*halfCloseDialConfig)
		instance := core.MustFromContext(instanceContext)
		dispatcher, ok := instance.GetFeature(routing.DispatcherType()).(routing.Dispatcher)
		if !ok {
			return nil, errHalfClose
		}
		ctx := dispatchContext{Context: config.request, instanceValues: instanceContext}
		link, err := dispatcher.Dispatch(ctx, config.destination)
		if err != nil {
			return nil, err
		}
		uplink, ok := link.Writer.(io.Closer)
		if !ok {
			common.Interrupt(link.Reader)
			common.Interrupt(link.Writer)
			return nil, errHalfClose
		}
		conn := cnc.NewConnection(cnc.ConnectionInputMulti(link.Writer), cnc.ConnectionOutputMulti(link.Reader))
		return &halfCloseConnection{Conn: conn, uplink: uplink}, nil
	}))
}

// DialHalfClose opens a stream through the existing Xray dispatcher while
// retaining the uplink pipe so a tunnel can signal EOF independently.
func (r *Runtime) DialHalfClose(host string, port int) (int64, error) {
	return r.dial(host, port, func(ctx context.Context, instance *core.Instance, destination net.Destination) (net.Conn, error) {
		conn, err := core.CreateObject(instance, &halfCloseDialConfig{request: ctx, destination: destination})
		if err != nil {
			return nil, err
		}
		return conn.(net.Conn), nil
	})
}

// CloseWrite completes a half-close stream's upload while keeping its reply
// readable. CloseStream still cancels both directions.
func (r *Runtime) CloseWrite(id int64) error {
	handle, err := r.lookup(id)
	if err != nil {
		return err
	}
	conn, ok := handle.conn.(*halfCloseConnection)
	if !ok {
		return errHalfClose
	}
	return conn.CloseWrite()
}
