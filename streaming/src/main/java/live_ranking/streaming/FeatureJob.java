package live_ranking.streaming;

import java.nio.file.Path;
import java.time.Duration;
import org.apache.flink.api.common.eventtime.WatermarkStrategy;
import org.apache.flink.api.common.serialization.SimpleStringEncoder;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.configuration.CheckpointingOptions;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.configuration.ExternalizedCheckpointRetention;
import org.apache.flink.configuration.PipelineOptions;
import org.apache.flink.configuration.RestartStrategyOptions;
import org.apache.flink.configuration.StateRecoveryOptions;
import org.apache.flink.connector.file.sink.FileSink;
import org.apache.flink.connector.file.src.FileSource;
import org.apache.flink.connector.file.src.reader.TextLineInputFormat;
import org.apache.flink.streaming.api.datastream.DataStream;
import org.apache.flink.streaming.api.datastream.SingleOutputStreamOperator;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.apache.flink.util.OutputTag;
import org.apache.flink.util.ParameterTool;

/**
 * Computes the features of a plan for a file of events and requests, in one process.
 *
 * <p>Options: --plan, --input and --output; --disorder-ms, how much later than its time a line may come;
 * --clock-every-ms, how often the job works off what has become due; --parallelism; --per-second, to slow the replay
 * down; --checkpoints and --checkpoint-every-ms, to survive a crash; and --resume with the checkpoint to continue from.
 */
public final class FeatureJob {
  private static final OutputTag<String> WITHOUT_KEY = new OutputTag<>("without-key", Types.STRING);
  private static final OutputTag<String> LATE = new OutputTag<>("late", Types.STRING);

  private FeatureJob() {}

  public static void main(String[] arguments) throws Exception {
    ParameterTool options = ParameterTool.fromArgs(arguments);
    Plan plan = Plan.read(Path.of(options.getRequired("plan")));
    StreamExecutionEnvironment environment =
        StreamExecutionEnvironment.createLocalEnvironment(options.getInt("parallelism", 2), configuration(options));

    SingleOutputStreamOperator<Item> items =
        environment
            .fromSource(
                FileSource.forRecordStreamFormat(
                        new TextLineInputFormat(), new org.apache.flink.core.fs.Path(options.getRequired("input")))
                    .build(),
                WatermarkStrategy.noWatermarks(),
                "read")
            .setParallelism(1)
            .uid("read")
            .process(new Route(plan, WITHOUT_KEY, options.getLong("per-second", 0)))
            .returns(Types.POJO(Item.class))
            .setParallelism(1)
            .uid("route");

    SingleOutputStreamOperator<String> answers =
        items
            .assignTimestampsAndWatermarks(
                WatermarkStrategy.<Item>forBoundedOutOfOrderness(Duration.ofMillis(options.getLong("disorder-ms", 0)))
                    .withTimestampAssigner((item, ignored) -> item.timeMs()))
            .setParallelism(1)
            .uid("time")
            .keyBy(item -> item.key)
            .process(new Features(plan, LATE))
            .returns(Types.STRING)
            .uid("features");

    String output = options.getRequired("output");
    write(answers.union(items.getSideOutput(WITHOUT_KEY)), output + "/answers");
    write(answers.getSideOutput(LATE), output + "/late");
    environment.execute("features");
  }

  private static void write(DataStream<String> lines, String folder) {
    lines
        .sinkTo(
            FileSink.forRowFormat(new org.apache.flink.core.fs.Path(folder), new SimpleStringEncoder<String>("UTF-8"))
                .build())
        .uid(folder.substring(folder.lastIndexOf('/') + 1));
  }

  private static Configuration configuration(ParameterTool options) {
    Configuration configuration = new Configuration();
    // Fail instead of falling back to slow, unchecked serialization.
    configuration.set(PipelineOptions.GENERIC_TYPES, false);
    // A crash must be visible. Whoever started the job decides how to continue.
    configuration.set(RestartStrategyOptions.RESTART_STRATEGY, "disable");
    configuration.set(
        PipelineOptions.AUTO_WATERMARK_INTERVAL, Duration.ofMillis(options.getLong("clock-every-ms", 200)));
    if (options.has("checkpoints")) {
      configuration.set(
          CheckpointingOptions.CHECKPOINTING_INTERVAL,
          Duration.ofMillis(options.getLong("checkpoint-every-ms", 10_000)));
      configuration.set(CheckpointingOptions.CHECKPOINT_STORAGE, "filesystem");
      configuration.set(
          CheckpointingOptions.CHECKPOINTS_DIRECTORY,
          Path.of(options.get("checkpoints")).toAbsolutePath().toUri().toString());
      configuration.set(
          CheckpointingOptions.EXTERNALIZED_CHECKPOINT_RETENTION,
          ExternalizedCheckpointRetention.RETAIN_ON_CANCELLATION);
    }
    if (options.has("resume")) {
      configuration.set(StateRecoveryOptions.SAVEPOINT_PATH, options.get("resume"));
    }
    return configuration;
  }
}
