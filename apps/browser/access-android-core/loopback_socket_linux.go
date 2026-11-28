package main

import "golang.org/x/sys/unix"

func newLoopbackSocket() (int, error) {
	// The native browser can fork independently of Go's fork lock.
	return unix.Socket(unix.AF_INET, unix.SOCK_STREAM|unix.SOCK_CLOEXEC, unix.IPPROTO_TCP)
}

func holdLoopbackSocket(fd int) error {
	// Linux permits multiple bind-only sockets with SO_REUSEADDR. Reserve
	// the address exclusively with listen while dropping all incoming
	// packets so the kernel cannot queue a preauthorization connection.
	drop := unix.SockFilter{Code: unix.BPF_RET | unix.BPF_K}
	filter := unix.SockFprog{Len: 1, Filter: &drop}
	if err := unix.SetsockoptSockFprog(fd, unix.SOL_SOCKET, unix.SO_ATTACH_FILTER, &filter); err != nil {
		return err
	}
	return unix.Listen(fd, unix.SOMAXCONN)
}

func enableLoopbackSocket(fd int) error {
	return unix.SetsockoptInt(fd, unix.SOL_SOCKET, unix.SO_DETACH_FILTER, 0)
}
