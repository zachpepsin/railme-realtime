import com.google.transit.realtime.GtfsRealtime.*;
import java.io.FileInputStream;
import java.util.*;
/** Decode realtime.pb with the gtfs-realtime-bindings jar on the classpath (RailMe 4.1 uses 0.2.0) and print
 *  one line per fact, so the Python tests can compare with what they decoded. Usage: CheckRealtime FILE
 *  (tests/test_end_to_end.py compiles and runs it when GTFS_RT_JAVA_CLASSPATH names the jars). */
public class CheckRealtime {
  public static void main(String[] args) throws Exception {
    FeedMessage fm = FeedMessage.parseFrom(new FileInputStream(args[0]));
    FeedHeader h = fm.getHeader();
    System.out.println("version=" + h.getGtfsRealtimeVersion() + " incrementality=" + h.getIncrementality().name()
        + " timestamp=" + h.getTimestamp() + " entities=" + fm.getEntityCount()
        + " headerUnknown=" + h.getUnknownFields().asMap().keySet());
    Map<String, Integer> tu = new TreeMap<>();
    int alerts = 0, unknown = 0;
    Set<String> ids = new HashSet<>();
    for (FeedEntity e : fm.getEntityList()) {
      ids.add(e.getId());
      if (!e.getUnknownFields().asMap().isEmpty()) unknown++;
      if (e.hasAlert()) {
        alerts++;
        Alert a = e.getAlert();
        if (!a.getUnknownFields().asMap().isEmpty()) unknown++;
        String d = a.getDescriptionText().getTranslationCount() > 0 ? a.getDescriptionText().getTranslation(0).getText() : "";
        System.out.println("alert " + e.getId() + " periods=" + a.getActivePeriodCount() + " informed="
            + a.getInformedEntityCount() + " desc=" + d.replace("\n", "\\n"));
      }
      if (e.hasTripUpdate()) {
        TripDescriptor t = e.getTripUpdate().getTrip();
        if (!t.getUnknownFields().asMap().isEmpty()) unknown++;
        tu.merge(t.getStartDate() + " " + t.getScheduleRelationship().name(), 1, Integer::sum);
      }
    }
    System.out.println("alerts=" + alerts + " trip_updates=" + tu + " unique_ids=" + (ids.size() == fm.getEntityCount())
        + " unknown_field_messages=" + unknown);
  }
}
