//go:build !linux

package main

import (
	"syscall"

	"golang.org/x/sys/unix"
)

func newLoopbackSocket() (int, error) {
	// Darwin has no SOCK_CLOEXEC option.
	syscall.ForkLock.RLock()
	defer syscall.ForkLock.RUnlock()
	fd, err := unix.Socket(unix.AF_INET, unix.SOCK_STREAM, unix.IPPROTO_TCP)
	if err == nil {
		unix.CloseOnExec(fd)
	}
	return fd, err
}

func holdLoopbackSocket(int) error { return nil }

func enableLoopbackSocket(fd int) error { return unix.Listen(fd, unix.SOMAXCONN) }
