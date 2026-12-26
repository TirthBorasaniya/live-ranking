package live_ranking.streaming;

import java.util.List;
import org.apache.flink.streaming.api.functions.ProcessFunction;
import org.apache.flink.util.Collector;
import org.apache.flink.util.OutputTag;

/**
 * Reads a line and sends it to every group that it concerns.
 *
 * <p>A line holds the time, the event or "?" for a request, the sign or the id, the counted time, the keys and the
 * values, separated by tabs.
 */
final class Route extends ProcessFunction<String, Item> {
  private static final long serialVersionUID = 1L;
  private static final int FIXED = 4;

  private final Plan plan;
  private final OutputTag<String> answers;
  private final long perSecond;
  private long lines;

  Route(Plan plan, OutputTag<String> answers, long perSecond) {
    this.plan = plan;
    this.answers = answers;
    this.perSecond = perSecond;
  }

  @Override
  public void processElement(String line, Context context, Collector<Item> out) throws Exception {
    slowDown();
    String[] fields = line.split("\t", -1);
    boolean request = fields[1].equals(Item.REQUEST);
    for (int number = 0; number < plan.groups().size(); number++) {
      Plan.Group group = plan.groups().get(number);
      if (!request && !group.event().equals(fields[1])) {
        continue;
      }
      String key = key(number, group, fields);
      if (key == null) {
        if (request) {
          context.output(answers, withoutKey(number, group, fields[2]));
        }
        continue;
      }
      Item item = new Item();
      item.group = number;
      item.key = key;
      item.id = request ? Long.parseLong(fields[2]) : -1;
      item.timeUs = Long.parseLong(fields[0]);
      if (!request) {
        item.sign = Integer.parseInt(fields[2]);
        item.countedUs = Long.parseLong(fields[3]);
        item.values = values(fields);
      }
      out.collect(item);
    }
  }

  private static String key(int number, Plan.Group group, String[] fields) {
    StringBuilder key = new StringBuilder().append(number);
    for (int position : group.per()) {
      String value = fields[FIXED + position];
      if (value.equals(Item.MISSING)) {
        return null;
      }
      key.append('\t').append(value);
    }
    return key.toString();
  }

  private long[] values(String[] fields) {
    List<String> names = plan.values();
    long[] values = new long[names.size()];
    for (int position = 0; position < values.length; position++) {
      String value = fields[FIXED + plan.keys().size() + position];
      values[position] = value.equals(Item.MISSING) ? 0 : Long.parseLong(value);
    }
    return values;
  }

  private static String withoutKey(int number, Plan.Group group, String id) {
    StringBuilder answer = new StringBuilder(id).append('\t').append(number);
    for (Plan.Feature feature : group.features()) {
      answer.append('\t').append(feature.missing());
    }
    return answer.toString();
  }

  private void slowDown() throws InterruptedException {
    if (perSecond > 0 && ++lines % Math.max(1, perSecond / 100) == 0) {
      Thread.sleep(10);
    }
  }
}
