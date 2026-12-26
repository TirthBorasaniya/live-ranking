package live_ranking.streaming;

import static org.junit.jupiter.api.Assertions.assertEquals;

import java.util.List;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.apache.flink.streaming.util.ProcessFunctionTestHarnesses;
import org.apache.flink.util.OutputTag;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

/** What the comparison with the batch engine does not see: the size of the state, and events that come too late. */
final class FeaturesTest {
  private static final long MINUTE_MS = 60_000L;
  private static final long MINUTE_US = 60_000_000L;
  private static final OutputTag<String> LATE = new OutputTag<>("late", Types.STRING);
  private static final Plan PLAN =
      new Plan(
          List.of("post"),
          List.of("length"),
          List.of(
              new Plan.Group(
                  "like",
                  List.of(0),
                  List.of(
                      new Plan.Feature("likes", "count", MINUTE_US, 10, -1, List.of(), null),
                      new Plan.Feature("words", "sum", 5 * MINUTE_US, 3, 0, List.of(), null),
                      new Plan.Feature("quiet", "since", 2 * MINUTE_US, 15, -1, List.of(), null)))));

  private KeyedOneInputStreamOperatorTestHarness<String, Item, String> job;

  @BeforeEach
  void start() throws Exception {
    job =
        ProcessFunctionTestHarnesses.forKeyedProcessFunction(
            new Features(PLAN, LATE), item -> item.key, Types.STRING);
  }

  @AfterEach
  void stop() throws Exception {
    job.close();
  }

  /** A like of a post, or a request for its features if it has an id. */
  private void send(long id, int minute) throws Exception {
    Item item = new Item();
    item.key = "0\tpost";
    item.id = id;
    item.timeUs = minute * MINUTE_US;
    item.countedUs = item.timeUs;
    item.sign = 1;
    item.values = new long[] {7};
    job.processElement(item, item.timeMs());
  }

  /** One like in every minute, each known before the next one. */
  private void likes(int first, int end) throws Exception {
    for (int minute = first; minute < end; minute++) {
      send(-1, minute);
      job.processWatermark(minute * MINUTE_MS);
    }
  }

  @Test
  void theStateDoesNotGrowWithTime() throws Exception {
    likes(0, 100);
    long size = job.snapshot(1, 1).getStateSize();
    likes(100, 1000);
    assertEquals(size, job.snapshot(2, 2).getStateSize());
  }

  @Test
  void anEventThatComesTooLateCountsForTheNextRequests() throws Exception {
    send(-1, 4);
    send(1, 6);
    send(-1, 7);
    job.processWatermark(8 * MINUTE_MS);
    send(-1, 5);
    send(2, 9);
    job.processWatermark(10 * MINUTE_MS);
    // The second request sees all three likes. The last of them is still the one of minute 7.
    assertEquals(List.of("1\t0\t1\t7\t120.0", "2\t0\t3\t21\t120.0"), job.extractOutputValues());
    assertEquals(1, job.getSideOutput(LATE).size());
  }

  @Test
  void aKeyWithoutNewEventsLeavesNothingBehind() throws Exception {
    likes(0, 100);
    // The last like was in minute 99. Of all windows, the one with 15 steps of two minutes reaches it longest.
    job.processWatermark(130 * MINUTE_MS - 1);
    assertEquals(1, job.numKeyedStateEntries());
    job.processWatermark(130 * MINUTE_MS);
    assertEquals(0, job.numKeyedStateEntries());
    assertEquals(0, job.numEventTimeTimers());
  }
}
