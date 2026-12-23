import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.ResultSet;
import java.sql.Statement;

/**
 * Runs SQL over JDBC with the application's own driver, so lab.py needs no database client
 * (psql, sqlplus) and no container to talk to the database.
 *
 *   java -cp <tools>:<driver.jar> DbTool <jdbc-url> <user> <password> <sql> [<sql> ...]
 *
 * Statements run one by one in autocommit mode. Rows of a query are printed one per line,
 * columns joined with '|' (like psql -qAt). Exit code 1 with the error on stderr.
 */
public class DbTool {
    public static void main(String[] a) throws Exception {
        if (a.length < 4) {
            System.err.println("usage: DbTool <jdbc-url> <user> <password> <sql>...");
            System.exit(2);
        }
        try (Connection c = DriverManager.getConnection(a[0], a[1], a[2]); Statement s = c.createStatement()) {
            for (int i = 3; i < a.length; i++) {
                if (s.execute(a[i])) {
                    try (ResultSet rs = s.getResultSet()) {
                        int n = rs.getMetaData().getColumnCount();
                        while (rs.next()) {
                            StringBuilder b = new StringBuilder();
                            for (int k = 1; k <= n; k++) {
                                if (k > 1) b.append('|');
                                b.append(rs.getString(k));
                            }
                            System.out.println(b);
                        }
                    }
                }
            }
        } catch (Exception e) {
            System.err.println(e);
            System.exit(1);
        }
    }
}
