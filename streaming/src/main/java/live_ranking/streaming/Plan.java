package live_ranking.streaming;

import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.IOException;
import java.io.Serializable;
import java.nio.file.Path;
import java.util.List;

/** The checked feature definitions, as Python writes them. Lengths are in microseconds and steps. */
public record Plan(List<String> keys, List<String> values, List<Group> groups) implements Serializable {

  /** Features of the same event with the same keys. {@code per} holds positions in {@code keys}. */
  public record Group(String event, List<Integer> per, List<Feature> features) implements Serializable {}

  /**
   * One number per request.
   *
   * @param value position in {@code values} of the column to add up, or -1 to count
   * @param weights of an event by its age in steps, for a fading count
   * @param initial what the feature has without an event or a key, or null
   */
  public record Feature(
      String name,
      String combine,
      long stepUs,
      int steps,
      int value,
      List<Double> weights,
      Double initial)
      implements Serializable {

    boolean isSince() {
      return combine.equals("since");
    }

    boolean isWhole() {
      return combine.equals("count") || combine.equals("sum");
    }

    /** Writes the default the way that the engine writes other values of this feature. */
    String missing() {
      if (initial == null) {
        return Item.MISSING;
      }
      return isWhole() ? Long.toString(initial.longValue()) : initial.toString();
    }
  }

  static Plan read(Path file) throws IOException {
    return new ObjectMapper().readValue(file.toFile(), Plan.class);
  }
}
