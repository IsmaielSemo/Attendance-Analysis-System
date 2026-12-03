# database.py -> connects and retrieves information from SQL Server

import pyodbc
import re
from datetime import datetime, timedelta
from collections import namedtuple
from config import ATTENDANCE_CONNECTION_STRING, AUTH_CONNECTION_STRING

Record = namedtuple(
    'Record',
    ['BadgeID', 'Datetime', 'InOut', 'Branch', 'VerifyMode']
)


def get_connection():
    return pyodbc.connect(ATTENDANCE_CONNECTION_STRING)


def get_auth_connection():
    conn = pyodbc.connect(AUTH_CONNECTION_STRING)
    cursor = conn.cursor()
    cursor.execute("SELECT DB_NAME()")
    return conn


def get_dynamic_ip_mapping():
    """
    Dynamically queries dbo.Machine to build the IP mapping dictionary.

    Machine columns used:
    IP, Name, Direction, Location, Username, Password.
    """
    mapping = {}
    conn = None
    cursor = None

    try:
        conn = get_connection()
        cursor = conn.cursor()

        cursor.execute("""
            SELECT
                [IP],
                [port],
                [Name],
                [modelid],
                [ModelName],
                [Direction],
                [Location],
                [Active],
                [Username],
                [Password]
            FROM dbo.Machine
        """)

        rows = cursor.fetchall()

        for row in rows:
            ip_val = (
                re.sub(r'[^\d\.]', '', str(row[0])).strip()
                if row[0] is not None else ''
            )

            branch_name = (
                str(row[2]).strip()
                if row[2] is not None else ''
            )

            location_val = (
                str(row[6]).strip()
                if row[6] is not None else ''
            )

            direction_flag = (
                str(row[5]).strip()
                if row[5] is not None else ''
            )

            username = (
                str(row[8]).strip()
                if row[8] is not None else ''
            )

            password = (
                str(row[9]).strip()
                if row[9] is not None else ''
            )

            if direction_flag == '1':
                in_out = 'IN'
            elif direction_flag == '2':
                in_out = 'OUT'
            else:
                in_out = 'UNKNOWN'

            if ip_val:
                mapping[ip_val] = {
                    'in_out': in_out,
                    'branch': branch_name,
                    'location': location_val,
                    'username': username,
                    'password': password
                }

    except Exception as e:
        print(f"Error loading dynamic IP mapping from dbo.Machine: {e}")

    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()

    return mapping


def clean_badge_id(value):
    if value is None:
        return None

    badge = str(value).strip()

    if badge.endswith(".0"):
        badge = badge[:-2]

    badge = re.sub(r"[^\w]", "", badge)

    if badge.lower() in {"", "nan", "none", "null", "nat"}:
        return None

    return badge


def get_unique_locations():
    """
    Retrieves all distinct, non-empty locations from dbo.Machine.

    Locations are dynamic. Any new location added to dbo.Machine
    will automatically become available in the dashboard filter.
    """
    conn = None
    cursor = None

    try:
        conn = get_connection()
        cursor = conn.cursor()

        cursor.execute("""
            SELECT DISTINCT
                LTRIM(RTRIM([Location])) AS Location
            FROM dbo.Machine
            WHERE [Location] IS NOT NULL
              AND LTRIM(RTRIM([Location])) <> ''
            ORDER BY Location
        """)

        locations = []

        for row in cursor.fetchall():
            if row[0] is not None:
                location = str(row[0]).strip()

                if location and location not in locations:
                    locations.append(location)

        return locations

    except pyodbc.Error as e:
        print(f"Database error while retrieving locations: {e}")
        return []

    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()


def get_attendance(
        badge_id,
        start_date,
        end_date,
        locations=None,
        location=None
):
    """
    Retrieves attendance records from HIK, ZK, and ManualEntry.

    Parameters:
        badge_id:
            None or "All" means all badges.

        start_date:
            First date to include.

        end_date:
            Last date to include.

        locations:
            A list of selected locations.
            None or an empty list means all locations.
            ["All"] also means all locations.

        location:
            Legacy single-location argument, retained for compatibility
            with any older code that may still call this function.

    Location filtering is performed using the IP-to-location mapping
    from dbo.Machine.
    """

    # ----------------------------------------------------------
    # 1. NORMALIZE THE LOCATION FILTER
    # ----------------------------------------------------------

    if locations is None and location is not None:
        locations = [location]

    if isinstance(locations, str):
        locations = [locations]

    selected_locations = set()

    for selected in locations or []:
        if selected is None:
            continue

        selected_value = str(selected).strip()

        if not selected_value:
            continue

        if selected_value.casefold() == "all":
            selected_locations = set()
            break

        selected_locations.add(selected_value.casefold())

    # An empty set means all locations.

    # ----------------------------------------------------------
    # 2. PREPARE DATE RANGE
    # ----------------------------------------------------------

    end_date_plus_one = end_date + timedelta(days=1)
    params = [start_date, end_date_plus_one]

    # ----------------------------------------------------------
    # 3. LOAD IP-TO-LOCATION MAPPING
    # ----------------------------------------------------------

    ip_mapping = get_dynamic_ip_mapping()

    # ----------------------------------------------------------
    # 4. SQL QUERIES
    # ----------------------------------------------------------

    hik_query = """
        SELECT UserID, DeviceIP, [EventTime], [minor]
        FROM dbo.HikAccessLog
        WHERE [EventTime] >= ? AND [EventTime] < ?
    """

    zk_query = """
        SELECT code, Ip, Datetime
        FROM dbo.ZK_log
        WHERE Datetime >= ? AND Datetime < ?
    """

    manual_query = """
        SELECT code, Ip, Datetime
        FROM dbo.ManualEntry
        WHERE Datetime >= ? AND Datetime < ?
    """

    raw_data = []

    conn = None
    cursor = None

    try:
        conn = get_connection()
        cursor = conn.cursor()

        cursor.execute(hik_query, params)
        raw_data.extend([
            ('HIK', row)
            for row in cursor.fetchall()
        ])

        cursor.execute(zk_query, params)
        raw_data.extend([
            ('ZK', row)
            for row in cursor.fetchall()
        ])

        cursor.execute(manual_query, params)
        raw_data.extend([
            ('MANUAL', row)
            for row in cursor.fetchall()
        ])

    finally:
        if cursor:
            cursor.close()

        if conn:
            conn.close()

    # ----------------------------------------------------------
    # 5. PROCESS AND FILTER RECORDS
    # ----------------------------------------------------------

    records = []
    seen = set()

    for source_type, row in raw_data:

        b_id = clean_badge_id(row[0])

        ip = (
            re.sub(r'[^\d\.]', '', str(row[1]).strip())
            if row[1] is not None else ''
        )

        dt_val = row[2]

        # Default verification method.
        verify_mode = 'N/A'

        # Determine verification method only for Hikvision.
        if source_type == 'HIK':

            minor_val = row[3]

            try:
                minor_int = (
                    int(minor_val)
                    if minor_val is not None else None
                )
            except (ValueError, TypeError):
                minor_int = None

            if minor_int == 1:
                verify_mode = 'Card'

            elif minor_int == 38:
                verify_mode = 'Fingerprint'

            elif minor_int == 75:
                verify_mode = 'Face'

            # Unknown codes remain N/A.
            # A valid attendance punch is never discarded
            # because its verification method is unknown.

        # Ignore invalid badge IDs or missing timestamps.
        if b_id is None or dt_val is None:
            continue

        # Apply badge filter.
        if badge_id is not None and str(badge_id) != 'All':
            if b_id != str(badge_id):
                continue

        # Convert timestamp.
        if isinstance(dt_val, str):
            try:
                dt = datetime.strptime(
                    dt_val[:19],
                    "%Y-%m-%d %H:%M:%S"
                )
            except ValueError:
                continue

        elif isinstance(dt_val, datetime):
            dt = dt_val

        else:
            continue

        # ------------------------------------------------------
        # 6. GET DEVICE INFORMATION USING ITS IP
        # ------------------------------------------------------

        device_info = ip_mapping.get(
            ip,
            {
                'in_out': 'UNKNOWN',
                'branch': 'UNKNOWN',
                'location': ''
            }
        )

        in_out = device_info['in_out']
        branch = device_info['branch']

        record_location = str(
            device_info.get('location') or ''
        ).strip()

        # ------------------------------------------------------
        # 7. APPLY MULTI-LOCATION FILTER
        # ------------------------------------------------------

        # If selected_locations is empty, include every location.
        # Otherwise, include only records whose device location
        # matches one of the selected locations.

        if selected_locations:
            if record_location.casefold() not in selected_locations:
                continue

        # ------------------------------------------------------
        # 8. REMOVE DUPLICATES
        # ------------------------------------------------------

        ident = (
            source_type,
            b_id,
            dt,
            ip,
            in_out,
            verify_mode
        )

        if ident in seen:
            continue

        seen.add(ident)

        # ------------------------------------------------------
        # 9. ADD FINAL RECORD
        # ------------------------------------------------------

        records.append(
            Record(
                BadgeID=b_id,
                Datetime=dt,
                InOut=in_out,
                Branch=branch,
                VerifyMode=verify_mode
            )
        )

    # Sort by badge ID and timestamp.
    records.sort(
        key=lambda x: (x.BadgeID, x.Datetime)
    )

    return records


def get_unique_badges():
    query = """
        SELECT CAST(UserID AS VARCHAR(50)) AS BadgeID
        FROM HikAccessLog

        UNION

        SELECT CAST(code AS VARCHAR(50)) AS BadgeID
        FROM ZK_log

        UNION

        SELECT CAST(code AS VARCHAR(50)) AS BadgeID
        FROM ManualEntry
    """

    conn = None
    cursor = None

    try:
        conn = get_connection()
        cursor = conn.cursor()

        cursor.execute(query)
        rows = cursor.fetchall()

        cleaned_badges = set()

        for row in rows:
            b_id = clean_badge_id(row[0])

            if b_id is not None:
                cleaned_badges.add(b_id)

        return sorted(cleaned_badges)

    except pyodbc.Error as e:
        print(f"Database error while retrieving unique badges: {e}")
        return []

    finally:
        if cursor:
            cursor.close()

        if conn:
            conn.close()