package live_ranking.streaming;

import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import org.apache.flink.api.common.functions.OpenContext;
import org.apache.flink.api.common.state.MapState;
import org.apache.flink.api.common.state.MapStateDescriptor;
import org.apache.flink.api.common.state.ValueState;
import org.apache.flink.api.common.state.ValueStateDescriptor;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.api.functions.KeyedProcessFunction;
import org.apache.flink.util.Collector;
import org.apache.flink.util.OutputTag;

/**
 * Keeps the running totals of one key and answers its requests.
 *
 * <p>Items wait until nothing earlier can arrive any more. Then they are worked off in the order of their time, and a
 * request comes before the events of the same moment. So a request sees exactly the events that became known before it.
 */
final class Features extends KeyedProcessFunction<String, Item, String> {
  private static final long serialVersionUID = 1L;
  private static final long US_PER_MS = 1000L;
  private static final long US_PER_SECOND = 1_000_000L;
  private static final int SERIES_SHIFT = 48;

  /** Totals of one column, or counts, in steps of one length. Features with the same steps share them. */
  private record Series(long stepUs, int value, int steps) {
    boolean holds(Plan.Feature feature) {
      return stepUs == feature.stepUs() && value == feature.value();
    }

    /** The first moment at which no window reaches the step any more. */
    long endUs(long step) {
      return (step + steps + 1) * stepUs;
    }
  }

  private final Plan plan;
  private final OutputTag<String> late;
  private transient List<List<Series>> series;
  private transient MapState<Long, List<Item>> waiting;
  private transient MapState<Long, Long> totals;
  private transient ValueState<Long> last;

  Features(Plan plan, OutputTag<String> late) {
    this.plan = plan;
    this.late = late;
  }

  @Override
  public void open(OpenContext context) {
    series = plan.groups().stream().map(Features::series).toList();
    waiting =
        getRuntimeContext()
            .getMapState(new MapStateDescriptor<>("waiting", Types.LONG, Types.LIST(Types.POJO(Item.class))));
    totals = getRuntimeContext().getMapState(new MapStateDescriptor<>("totals", Types.LONG, Types.LONG));
    last = getRuntimeContext().getState(new ValueStateDescriptor<>("last", Types.LONG));
  }

  private static List<Series> series(Plan.Group group) {
    List<Series> found = new ArrayList<>();
    for (Plan.Feature feature : group.features()) {
      if (feature.isSince()) {
        continue;
      }
      Series needed = new Series(feature.stepUs(), feature.value(), feature.steps());
      int number = find(found, feature);
      if (number < 0) {
        found.add(needed);
      } else if (found.get(number).steps() < needed.steps()) {
        found.set(number, needed);
      }
    }
    return found;
  }

  private static int find(List<Series> series, Plan.Feature feature) {
    for (int number = 0; number < series.size(); number++) {
      if (series.get(number).holds(feature)) {
        return number;
      }
    }
    return -1;
  }

  @Override
  public void processElement(Item item, Context context, Collector<String> out) throws Exception {
    long timeMs = item.timeMs();
    if (timeMs <= context.timerService().currentWatermark()) {
      // Too late for requests that were already answered. It still counts for the next ones.
      context.output(late, item.id + "\t" + item.group + "\t" + item.timeUs);
      work(item, context, out);
      return;
    }
    List<Item> sameMoment = waiting.get(timeMs);
    if (sameMoment == null) {
      sameMoment = new ArrayList<>(1);
      context.timerService().registerEventTimeTimer(timeMs);
    }
    sameMoment.add(item);
    waiting.put(timeMs, sameMoment);
  }

  @Override
  public void onTimer(long timeMs, OnTimerContext context, Collector<String> out) throws Exception {
    List<Item> due = waiting.get(timeMs);
    if (due != null) {
      due.sort(Comparator.<Item>comparingLong(item -> item.timeUs).thenComparing(item -> !item.isRequest()));
      for (Item item : due) {
        work(item, context, out);
      }
      waiting.remove(timeMs);
    }
    forget(timeMs * US_PER_MS, context.getCurrentKey());
  }

  private void work(Item item, Context context, Collector<String> out) throws Exception {
    if (item.isRequest()) {
      out.collect(answer(item));
    } else {
      count(item, context);
    }
  }

  private void count(Item event, Context context) throws Exception {
    List<Series> all = series.get(event.group);
    for (int number = 0; number < all.size(); number++) {
      Series one = all.get(number);
      long step = Math.floorDiv(event.countedUs, one.stepUs());
      if (one.endUs(step) <= event.timeUs) {
        continue; // Undoes something that no window reaches any more.
      }
      long amount = event.sign * (one.value() < 0 ? 1L : event.values[one.value()]);
      Long total = totals.get(place(number, step));
      if (total == null) {
        context.timerService().registerEventTimeTimer(one.endUs(step) / US_PER_MS);
      }
      totals.put(place(number, step), total == null ? amount : total + amount);
    }
    if (event.sign > 0) {
      long endUs = sinceEndUs(event.group, event.timeUs);
      Long lastUs = last.value();
      if (endUs > 0 && (lastUs == null || lastUs < event.timeUs)) {
        last.update(event.timeUs);
        context.timerService().registerEventTimeTimer(endUs / US_PER_MS);
      }
    }
  }

  /** The moment from which no window reaches an event at {@code timeUs}, or 0 if no feature needs it. */
  private long sinceEndUs(int group, long timeUs) {
    long endUs = 0;
    for (Plan.Feature feature : plan.groups().get(group).features()) {
      if (feature.isSince()) {
        long step = Math.floorDiv(timeUs, feature.stepUs());
        endUs = Math.max(endUs, (step + feature.steps() + 1) * feature.stepUs());
      }
    }
    return endUs;
  }

  /** Drops what no window reaches any more, so that keys without new events do not stay for ever. */
  private void forget(long nowUs, String key) throws Exception {
    int group = Integer.parseInt(key, 0, key.indexOf('\t'), 10);
    List<Series> all = series.get(group);
    for (int number = 0; number < all.size(); number++) {
      Series one = all.get(number);
      if (nowUs % one.stepUs() == 0) {
        totals.remove(place(number, nowUs / one.stepUs() - one.steps() - 1));
      }
    }
    Long lastUs = last.value();
    if (lastUs != null && sinceEndUs(group, lastUs) <= nowUs) {
      last.clear();
    }
  }

  private String answer(Item request) throws Exception {
    StringBuilder answer = new StringBuilder().append(request.id).append('\t').append(request.group);
    for (Plan.Feature feature : plan.groups().get(request.group).features()) {
      long now = Math.floorDiv(request.timeUs, feature.stepUs());
      answer.append('\t');
      if (feature.isSince()) {
        Long lastUs = last.value();
        boolean reached = lastUs != null && lastUs >= (now - feature.steps()) * feature.stepUs();
        answer.append(
            reached ? Double.toString((request.timeUs - lastUs) / (double) US_PER_SECOND) : feature.missing());
        continue;
      }
      int number = find(series.get(request.group), feature);
      long whole = 0;
      double weighted = 0;
      for (long step = now - feature.steps(); step <= now; step++) {
        Long total = totals.get(place(number, step));
        if (total != null) {
          whole += total;
          weighted += feature.isWhole() ? 0 : total * feature.weights().get((int) (now - step));
        }
      }
      answer.append(feature.isWhole() ? Long.toString(whole) : Double.toString(weighted));
    }
    return answer.toString();
  }

  private static long place(int series, long step) {
    return ((long) series << SERIES_SHIFT) + step;
  }
}
