package com.example.phase65;

/** Predictable single-process CPU hotspot for the Phase 6.5 real release gate. */
public final class HotCpuApplication {
    private HotCpuApplication() {}

    public static void main(String[] args) {
        long value = 1L;
        while (true) {
            value = spinCpu(value);
            if (value == Long.MIN_VALUE) {
                System.out.println(value);
            }
        }
    }

    public static long spinCpu(long seed) {
        long value = seed;
        for (int index = 0; index < 10_000_000; index++) {
            value = Long.rotateLeft(value ^ (index * 0x9E3779B97F4A7C15L), 13);
        }
        return value;
    }
}
