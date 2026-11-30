package com.prodigalgal.ircs.magnet;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertNotNull;

import com.zaxxer.hikari.HikariDataSource;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.core.namedparam.NamedParameterJdbcTemplate;
import org.springframework.jdbc.datasource.DriverManagerDataSource;
import tools.jackson.databind.ObjectMapper;

/** PostgreSQL regressions for preserving the first approval independently of provider observations. */
@EnabledIfEnvironmentVariable(named = "IRCS_TEST_POSTGRES_URL", matches = ".+")
class MagnetApprovalEvidenceIntegrationTest {

    private JdbcTemplate admin;
    private JdbcTemplate jdbc;
    private HikariDataSource pool;
    private String schema;
    private JdbcMagnetRepository repository;
    private UUID videoId;
    private MagnetProviderSummary provider;

    @BeforeEach
    void setUp() {
        String url = System.getenv("IRCS_TEST_POSTGRES_URL");
        String user = System.getenv("IRCS_TEST_POSTGRES_USER");
        String password = System.getenv("IRCS_TEST_POSTGRES_PASSWORD");
        admin = new JdbcTemplate(new DriverManagerDataSource(url, user, password));
        schema = "magnet_approval_" + UUID.randomUUID().toString().replace("-", "");
        admin.execute("create schema " + schema);
        pool = new HikariDataSource();
        pool.setJdbcUrl(url);
        pool.setUsername(user);
        pool.setPassword(password);
        pool.setConnectionInitSql("set search_path to " + schema);
        jdbc = new JdbcTemplate(pool);
        repository = new JdbcMagnetRepository(jdbc, new NamedParameterJdbcTemplate(pool), new ObjectMapper());
        createSchema();
        videoId = UUID.randomUUID();
        jdbc.update("insert into unified_videos (id) values (?)", videoId);
        provider = new MagnetProviderSummary(UUID.randomUUID(), "test_provider", "Test Provider", "TEST",
                "https://example.invalid", true, 1, "LOW", List.of("IMDB"), 0, 0, 1000,
                10, true, null, null, null, null, Instant.now(), Instant.now());
    }

    @AfterEach
    void tearDown() {
        if (pool != null) pool.close();
        if (admin != null && schema != null) admin.execute("drop schema if exists " + schema + " cascade");
    }

    @Test
    void repeatedWeakerObservationKeepsFirstApprovalAndLatestProviderEvidence() {
        String hash = "ABCDEF1234567890ABCDEF1234567890ABCDEF12";
        MagnetLinkSummary candidate = repository.upsertLink(videoId, provider, candidate(hash, "TITLE_NOT_CONFIRMED"), false);
        assertNull(candidate.approvalEvidence());
        MagnetLinkSummary approved = repository.upsertLink(videoId, provider,
                candidate(hash, "RETURNED_EXTERNAL_ID_CONFIRMED"), true);
        MagnetLinkSummary latest = repository.upsertLink(videoId, provider,
                candidate(hash, "TITLE_NOT_CONFIRMED"), false);

        assertEquals(candidate.id(), approved.id());
        assertEquals(approved.approvalEvidence(), latest.approvalEvidence());
        assertEquals("APPROVED", latest.status());
        assertEquals("AUTO", latest.approvalEvidence().get("origin"));
        assertEquals("RETURNED_EXTERNAL_ID_CONFIRMED", latest.approvalEvidence().get("reason"));
        assertEquals(91, latest.approvalEvidence().get("matchScore"));
        assertEquals("TITLE_NOT_CONFIRMED", jdbc.queryForObject(
                "select provider_evidence ->> 'identityReason' from magnet_links where info_hash = ?",
                String.class, hash));
    }

    @Test
    void manualApprovalSnapshotsContextAndLegacyApprovedRowStaysWithoutClaimedProvenance() {
        String manualHash = "1111111111111111111111111111111111111111";
        MagnetLinkSummary candidate = repository.upsertLink(videoId, provider,
                candidate(manualHash, "TITLE_REVIEW_REQUIRED"), false);
        MagnetLinkSummary manuallyApproved = repository.updateLinkStatus(videoId, candidate.id(), "APPROVED")
                .orElseThrow();
        assertEquals("MANUAL", manuallyApproved.approvalEvidence().get("origin"));
        assertEquals("MANUAL_APPROVAL", manuallyApproved.approvalEvidence().get("reason"));
        assertEquals("test_provider", manuallyApproved.approvalEvidence().get("providerCode"));
        assertNotNull(Instant.parse((String) manuallyApproved.approvalEvidence().get("approvedAt")));
        MagnetLinkSummary hidden = repository.updateLinkStatus(videoId, candidate.id(), "HIDDEN").orElseThrow();
        MagnetLinkSummary revised = repository.upsertLink(videoId, provider, candidate(manualHash, "TITLE_CONFIRMED"), true);
        assertEquals("HIDDEN", revised.status());
        assertEquals(hidden.approvalEvidence(), revised.approvalEvidence());

        String legacyHash = "2222222222222222222222222222222222222222";
        MagnetLinkSummary autoApproved = repository.upsertLink(videoId, provider,
                candidate(legacyHash, "TITLE_CONFIRMED"), true);
        jdbc.update("update magnet_links set provider_evidence = '{}'::jsonb where id = ?", autoApproved.id());
        assertNotNull(repository.findLinks(videoId).stream()
                .filter(link -> link.id().equals(autoApproved.id())).findFirst().orElseThrow());
        assertNull(repository.updateLinkStatus(videoId, autoApproved.id(), "APPROVED")
                .orElseThrow().approvalEvidence());
    }

    private MagnetProviderCandidate candidate(String hash, String reason) {
        return new MagnetProviderCandidate(hash, "magnet:?xt=urn:btih:" + hash,
                "Example Movie", 100L, "100 B", null, 10, 2, "1080p", "1080p",
                "IMDB", "tt1234567", 91, "https://example.invalid/torrent", List.of(),
                Map.of("identityPolicy", "v1", "identityReason", reason,
                        "approvalEvidence", Map.of("origin", "untrusted")));
    }

    private void createSchema() {
        jdbc.execute("create table unified_videos (id uuid primary key)");
        jdbc.execute("""
                create table magnet_links (
                    id uuid primary key, created_at timestamptz not null, updated_at timestamptz not null,
                    version bigint, unified_video_id uuid not null, provider_id uuid, provider_code varchar(64) not null,
                    info_hash varchar(64) not null, magnet_uri text not null, title varchar(500) not null,
                    size_bytes bigint, size_label varchar(100), published_at timestamptz, seeders integer, leechers integer,
                    quality varchar(50), resolution varchar(50), matched_external_id_type varchar(20) not null,
                    matched_external_id_value varchar(100) not null, match_score integer not null, status varchar(30) not null,
                    source_url varchar(1000), tags jsonb not null, provider_evidence jsonb not null,
                    first_seen_at timestamptz not null, last_seen_at timestamptz not null,
                    unique (unified_video_id, info_hash))
                """);
    }
}
