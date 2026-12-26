package app.screenwarden.child;

/** The limit rules, the same as in the Linux daemon's tracker. */
final class Policy {
    enum State { OK, WARNING, GRACE, LOCKED }

    static final int NO_LIMIT = -1;

    final int limitMinutes;
    final int warningMinutes;
    final int graceMinutes;

    Policy(int limitMinutes, int warningMinutes, int graceMinutes) {
        this.limitMinutes = limitMinutes;
        this.warningMinutes = warningMinutes;
        this.graceMinutes = graceMinutes;
    }

    State state(long used, long extra) {
        if (limitMinutes == NO_LIMIT) return State.OK;
        long left = remaining(used, extra);
        if (left <= -graceMinutes * 60L) return State.LOCKED;
        if (left <= 0) return State.GRACE;
        if (left <= warningMinutes * 60L) return State.WARNING;
        return State.OK;
    }

    /** Seconds left of today's limit; negative during and after the grace time. */
    long remaining(long used, long extra) {
        return limitMinutes * 60L + extra - used;
    }

    /** Seconds until the lock screen, never negative. */
    long untilLock(long used, long extra) {
        return Math.max(0, remaining(used, extra) + graceMinutes * 60L);
    }

    static String minutes(long seconds) {
        long m = (Math.max(0, seconds) + 59) / 60;
        return m < 60 ? m + " perc" : (m / 60) + " óra " + (m % 60) + " perc";
    }
}
