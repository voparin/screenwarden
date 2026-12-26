package app.screenwarden.child;

import static org.junit.Assert.assertEquals;

import org.junit.Test;

public class PolicyTest {
    private final Policy policy = new Policy(60, 5, 5);

    @Test
    public void followsTheDaemonsThresholds() {
        assertEquals(Policy.State.OK, policy.state(55 * 60 - 1, 0));
        assertEquals(Policy.State.WARNING, policy.state(55 * 60, 0));
        assertEquals(Policy.State.GRACE, policy.state(60 * 60, 0));
        assertEquals(Policy.State.GRACE, policy.state(65 * 60 - 1, 0));
        assertEquals(Policy.State.LOCKED, policy.state(65 * 60, 0));
    }

    @Test
    public void extraTimeUnlocks() {
        assertEquals(Policy.State.OK, policy.state(65 * 60, 15 * 60));
    }

    @Test
    public void noLimitNeverLocks() {
        assertEquals(Policy.State.OK, new Policy(Policy.NO_LIMIT, 5, 5).state(86400, 0));
    }

    @Test
    public void zeroGraceLocksAtTheLimit() {
        assertEquals(Policy.State.LOCKED, new Policy(1, 0, 0).state(60, 0));
    }

    @Test
    public void formatsMinutes() {
        assertEquals("0 perc", Policy.minutes(-5));
        assertEquals("1 perc", Policy.minutes(1));
        assertEquals("1 óra 5 perc", Policy.minutes(3900));
    }
}
