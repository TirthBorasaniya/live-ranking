package live_ranking.streaming;

/** An event or a request, on its way to one group of features. Flink needs public fields to store it. */
public final class Item {
  static final String MISSING = "\\N";
  static final String REQUEST = "?";

  /** Position of the group in the plan. */
  public int group;

  /** The group and the values of its keys. Items with the same key meet in the same place. */
  public String key = "";

  /** Id of a request, or -1 for an event. */
  public long id;

  /** When the event became known, or when the request was made. */
  public long timeUs;

  /** The moment that an event counts for. */
  public long countedUs;

  /** -1 if the event undoes an earlier one. */
  public int sign;

  public long[] values = {};

  boolean isRequest() {
    return id >= 0;
  }

  long timeMs() {
    return Math.floorDiv(timeUs, 1000L);
  }
}
